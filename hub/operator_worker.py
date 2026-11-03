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

log = logging.getLogger("research-hub-operator")
ALLOWED_TOOLS = "Bash,Read,Glob,Grep"
LOGIN_BACKOFF_CYCLES = 6  # with the default 5-minute cycle: look again in 30 minutes


def claude_bin(settings: Settings, home: Path) -> str:
    local = home / ".local/bin/claude"
    return settings.operator_claude_bin or (str(local) if local.exists() else shutil.which("claude") or "claude")


def build_command(binary: str, model: str) -> list[str]:
    return [binary, "-p", "--output-format", "json", "--model", model, "--permission-mode", "acceptEdits",
            "--allowedTools", ALLOWED_TOOLS]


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
    try:
        row = operator.run_once(db, now, invoke, settings.operator_model,
                                Path(settings.operator_state_dir).expanduser(),
                                timedelta(minutes=settings.operator_after_minutes), settings.operator_limit,
                                settings.offline_after_seconds)
    except operator.OperatorLoginExpired as exc:
        log.error("%s (%s)", operator.LOGIN_HELP, exc)
        return LOGIN_BACKOFF_CYCLES
    if row is not None:
        log.info("작업 %s: %s → %s", row.task_id, row.action, row.status)
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    if not settings.operator_enabled:
        log.warning("HUB_OPERATOR_ENABLED=false — 운영자를 끈 상태로 대기합니다")
    sessions, invoke, skip = make_sessionmaker(settings.database_url), invoker(settings), 0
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
