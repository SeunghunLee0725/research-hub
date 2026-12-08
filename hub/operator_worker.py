"""Operator process: every few minutes, hands one stuck task to a Claude model on the hub and applies its decision."""
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hub.config import Settings
from hub.db.session import make_sessionmaker
from hub.services import operator
from hub.services import router

log = logging.getLogger("research-hub-operator")
ALLOWED_TOOLS = "Bash,Read,Glob,Grep"
LOGIN_BACKOFF_CYCLES = 6  # with the default 5-minute cycle: look again in 30 minutes


def claude_bin(settings: Settings, home: Path) -> str:
    local = home / ".local/bin/claude"
    return settings.operator_claude_bin or (str(local) if local.exists() else shutil.which("claude") or "claude")


def build_command(binary: str, model: str) -> list[str]:
    return [binary, "-p", "--output-format", "json", "--model", model, "--permission-mode", "acceptEdits",
            "--allowedTools", ALLOWED_TOOLS]


MODEL_KEY = operator.MODEL_KEY


def codex_bin(settings: Settings, home: Path) -> str:
    local = home / ".npm-global/bin/codex"
    return settings.operator_codex_bin or (str(local) if local.exists() else shutil.which("codex") or "codex")


def build_codex_command(binary: str, model: str | None, state_dir: str) -> list[str]:
    """Codex writes only in the operator's state folder (its answer file) but may ssh to the machines to look."""
    return [binary, "exec", *(["-m", model] if model else []), "-s", "workspace-write",
            "-c", "sandbox_workspace_write.network_access=true", "-C", state_dir,
            "--skip-git-repo-check", "--ephemeral", "--color", "never", "-"]


def with_fallback(primary: operator.Invoke, secondary: operator.Invoke, secondary_label: str) -> operator.Invoke:
    """When the Claude login is dead, Codex judges instead, so a token outage does not also stop the operator."""
    def invoke(prompt: str, result_path: str) -> tuple[dict | None, str | None]:
        result, error = primary(prompt, result_path)
        if not error or not operator.is_login_error(error):
            return result, error
        log.warning("운영자 Claude 로그인 실패 → %s 로 판단: %s", secondary_label, error[:200])
        fallback, fallback_error = secondary(prompt, result_path)
        if fallback_error or fallback is None:
            log.error("운영자 대체 판단(%s)도 실패: %s", secondary_label, fallback_error or "결과 파일 없음")
            return None, error
        return {**fallback, MODEL_KEY: secondary_label}, None

    return invoke


def codex_invoker(settings: Settings, home: Path) -> operator.Invoke:
    binary, state_dir = codex_bin(settings, home), str(Path(settings.operator_state_dir).expanduser())

    def invoke(prompt: str, result_path: str) -> tuple[dict | None, str | None]:
        Path(state_dir).mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(build_codex_command(binary, settings.operator_codex_model, state_dir),
                                  input=prompt, capture_output=True, text=True,
                                  timeout=settings.operator_timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            return None, f"{settings.operator_timeout_minutes}분 제한 초과"
        except OSError as exc:
            return None, f"codex 실행 불가: {exc}"
        result = _read_result(result_path)
        if proc.returncode != 0 or result is None:
            return None, ((proc.stderr or proc.stdout)[-500:] or f"rc={proc.returncode}")
        return result, None

    return invoke


def _environment(token: str | None) -> dict[str, str]:
    return {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": token} if token else dict(os.environ)


def _read_result(path: str) -> dict | None:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _cli_error(stdout: str, stderr: str, returncode: int) -> str | None:
    try:
        data = json.loads(stdout)
    except ValueError:
        data = None
    if isinstance(data, dict) and not data.get("is_error") and returncode == 0:
        return None
    if isinstance(data, dict):
        return str(data.get("result") or data.get("error") or "")[:500] or f"rc={returncode}"
    return (stderr or stdout)[-500:] or f"rc={returncode}"


def invoker(settings: Settings, home: Path | None = None) -> operator.Invoke:
    binary = claude_bin(settings, home or Path.home())
    env = _environment(settings.operator_oauth_token)

    def invoke(prompt: str, result_path: str) -> tuple[dict | None, str | None]:
        try:
            proc = subprocess.run(build_command(binary, settings.operator_model), input=prompt, env=env,
                                  capture_output=True, text=True, timeout=settings.operator_timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            return None, f"{settings.operator_timeout_minutes}분 제한 초과"
        except OSError as exc:
            return None, f"claude 실행 불가: {exc}"
        error = _cli_error(proc.stdout, proc.stderr, proc.returncode)
        if error:
            return None, error
        return _read_result(result_path), None

    return invoke


def cycle(db, now: datetime, settings: Settings, invoke: operator.Invoke) -> int:
    """Returns how many cycles to skip before the next look (0 normally)."""
    codex_only = router.forced_provider() == "codex"
    model = f"codex/{settings.operator_codex_model or 'default'}" if codex_only else settings.operator_model
    try:
        row = operator.run_once(db, now, invoke, model,
                                Path(settings.operator_state_dir).expanduser(),
                                timedelta(minutes=settings.operator_after_minutes), settings.operator_limit,
                                settings.offline_after_seconds)
    except operator.OperatorLoginExpired as exc:
        help_text = "허브 머신에서 codex login 이 필요합니다" if codex_only else operator.LOGIN_HELP
        log.error("%s (%s)", help_text, exc)
        return LOGIN_BACKOFF_CYCLES
    if row is not None:
        log.info("작업 %s: %s → %s", row.task_id, row.action, row.status)
    return 0


def select_invoker(settings: Settings, home: Path) -> operator.Invoke:
    label = f"codex/{settings.operator_codex_model or 'default'}"
    if router.forced_provider() == "codex":
        codex = codex_invoker(settings, home)

        def invoke(prompt: str, result_path: str) -> tuple[dict | None, str | None]:
            result, error = codex(prompt, result_path)
            return ({**result, MODEL_KEY: label} if result is not None else None), error

        return invoke
    return with_fallback(invoker(settings, home), codex_invoker(settings, home), label)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    if not settings.operator_enabled:
        log.warning("HUB_OPERATOR_ENABLED=false — 운영자를 끈 상태로 대기합니다")
    invoke = select_invoker(settings, Path.home())
    sessions, skip = make_sessionmaker(settings.database_url), 0
    while True:
        if settings.operator_enabled and skip == 0:
            try:
                with sessions() as db:
                    skip = cycle(db, datetime.now(timezone.utc), settings, invoke)
            except Exception:  # keep the operator alive; the next cycle retries
                log.exception("operator cycle failed")
        else:
            skip = max(skip - 1, 0)
        time.sleep(settings.operator_every_seconds)


if __name__ == "__main__":
    sys.exit(main())
