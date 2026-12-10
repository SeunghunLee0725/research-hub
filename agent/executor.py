"""Leases steps from the hub and runs them: one model step at a time, plus any number of detached jobs."""
import logging
import subprocess
import threading
import time
from pathlib import Path

from agent.client import HubError
from agent.steps import claude_runner, codex_runner, git_output, run_job
from agent.steps.files import write_step_files
from agent.steps.media import form_images

log = logging.getLogger("research-hub-agent")
PROGRESS_EVERY_S = 60
COMPLETE_RETRIES = (5, 15, 30, 60)


def _last_line(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:300] if lines else None


class Executor:
    def __init__(self, client, state_dir: Path, claude_bin: str, model: str, use_systemd: bool = True,
                 codex_bin: str = "codex", codex_model: str | None = None, codex_sandbox: str = "workspace-write",
                 codex_effort: str | None = None):
        self._client, self._state = client, state_dir
        self._claude_bin, self._model, self._use_systemd = claude_bin, model, use_systemd
        self._codex = (codex_bin, codex_model, codex_sandbox, codex_effort)
        self._model_thread: threading.Thread | None = None
        self._progress_at: dict[int, float] = {}

    def _post(self, path: str, payload: dict) -> dict | None:
        try:
            return self._client.post(path, payload)
        except HubError as exc:
            log.warning("hub 요청 실패 %s: %s", path, exc)
            return None

    def _complete(self, step_id: int, status: str, result: dict | None, error_class: str | None,
                  delays=COMPLETE_RETRIES) -> None:
        """Results are expensive to reproduce, so keep trying through short hub restarts."""
        payload = {"status": status, "result": result, "error_class": error_class}
        for delay in (*delays, None):
            if self._post(f"/agent/v1/steps/{step_id}/complete", payload) is not None:
                return
            if delay is not None:
                time.sleep(delay)
        log.error("step %s 완료 보고 실패 — 임대 만료 후 재시도됩니다", step_id)

    def _watch_jobs(self, now: float) -> None:
        for job in run_job.load_jobs(self._state):
            status = run_job.poll(job)
            if status.state == "running":
                if now - self._progress_at.get(job.step_id, 0) >= PROGRESS_EVERY_S:
                    self._post(f"/agent/v1/steps/{job.step_id}/progress", {"message": _last_line(status.log_tail)})
                    self._progress_at[job.step_id] = now
                continue
            if status.state == "timeout":
                run_job.stop(job)
                self._complete(job.step_id, "failed", {"log_tail": status.log_tail}, "timeout")
            else:
                result = {"exit_code": status.exit_code, "duration_s": round(status.duration_s, 1),
                          "log_tail": status.log_tail, "log_path": job.log_path}
                error = "exit_nonzero" if status.exit_code != 0 else run_job.gate(job, status)
                record = run_job.write_record(job, status, error)
                if error in ("missing_artifacts", "missing_marker"):
                    result["missing"] = run_job.missing_artifacts(job)
                    result["success_marker"] = job.success_marker
                if record is not None:
                    result["run_result"] = str(record.relative_to(job.workdir))
                self._complete(job.step_id, "failed" if error else "succeeded", result, error)
            run_job.forget(job, self._state)
            self._progress_at.pop(job.step_id, None)

    def _run_model(self, step: dict) -> None:
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(PROGRESS_EVERY_S):
                self._post(f"/agent/v1/steps/{step['id']}/progress", {"message": None})

        pinger = threading.Thread(target=heartbeat, daemon=True)
        pinger.start()
        try:
            if step["model"] == "codex":
                status, result, error = codex_runner.run_model_step(step, *self._codex)
            else:
                status, result, error = claude_runner.run_model_step(step, self._claude_bin, self._model)
        except Exception:  # report instead of silently dropping the step
            log.exception("model step %s crashed", step["id"])
            status, result, error = "failed", None, "tool_error"
        finally:
            stop.set()
        if status == "succeeded":
            for upload in form_images(step["workdir"], result):
                self._post(f"/agent/v1/steps/{step['id']}/media", upload)
            if step["kind"] == "report" and step.get("git"):
                self._publish(step, result)
        self._complete(step["id"], status, result, error)

    def _publish(self, step: dict, result: dict | None) -> None:
        """보고가 끝난 PR 모드 작업을 초안 PR 로 낸다. 실패해도 보고는 그대로 둔다(변경은 브랜치에 남아 있다)."""
        git = step["git"]
        card = (result or {}).get("result_card") or {}
        body = "\n\n".join(x for x in (card.get("conclusion"), card.get("what_we_did"),
                                        "\n".join(f"- 한계: {lim}" for lim in card.get("limits", []))) if x)[:4000]
        try:
            url = git_output.publish(step["workdir"], git["branch"], git["title"], body or git["title"])
            message = f"초안 PR: {url}"
        except (git_output.GitOutputError, OSError, subprocess.SubprocessError) as exc:
            log.warning("PR 출력 실패 %s: %s", step["id"], exc)
            message = f"PR 을 열지 못했습니다(변경은 {git['branch']} 브랜치에 있음): {exc}"
        self._post(f"/agent/v1/steps/{step['id']}/progress", {"message": message[:500]})

    def model_busy(self) -> bool:
        return self._model_thread is not None and self._model_thread.is_alive()

    def wait_model(self, timeout: float | None = None) -> None:
        if self._model_thread is not None:
            self._model_thread.join(timeout)

    def tick(self, now: float) -> None:
        self._watch_jobs(now)
        if self.model_busy():
            return
        data = self._post("/agent/v1/lease", {})
        step = (data or {}).get("step")
        if not step:
            return
        step = {**step, "workdir": str(Path(step["workdir"]).expanduser())}
        if step.get("git"):
            try:
                git_output.prepare(step["workdir"], step["git"]["branch"])
            except (git_output.GitOutputError, OSError, subprocess.SubprocessError) as exc:
                log.warning("작업 브랜치 준비 실패: %s", exc)
                self._complete(step["id"], "failed", {"message": str(exc)[:500]}, "tool_error")
                return
        try:
            write_step_files(step["workdir"], step.get("files") or {})
        except (OSError, ValueError) as exc:
            log.warning("step files rejected: %s", exc)
            self._complete(step["id"], "failed", {"message": str(exc)[:500]}, "tool_error")
            return
        if step["kind"] == "run":
            try:
                run_job.launch(step, self._state, use_systemd=self._use_systemd)
                self._post(f"/agent/v1/steps/{step['id']}/progress", {"message": f"실행 시작: {step['command'][:200]}"})
            except (OSError, ValueError) as exc:
                log.warning("job launch failed: %s", exc)
                self._complete(step["id"], "failed", {"message": str(exc)[:500]}, "tool_error")
            return
        self._model_thread = threading.Thread(target=self._run_model, args=(step,), daemon=True)
        self._model_thread.start()
