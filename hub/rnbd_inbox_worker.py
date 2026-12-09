"""R&BD AI 견적 수신함 프로세스: 몇 분마다 「견적」 라벨 메일을 가져와 등록하고, Claude 로 품목을 뽑는다."""
import json
import logging
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from hub.config import Settings
from hub.db.session import make_sessionmaker
from hub.operator_worker import DENIED_TOOLS, _cli_error, _environment, _final_message, claude_bin
from hub.services.rnbd_extract import Invoke, extract_pending
from hub.services.rnbd_inbox import FormPost, GmailReader, gmail_call, ingest, refresh_access_token

log = logging.getLogger(__name__)
_IDLE_SECONDS = 300


def reader_from(settings: Settings, post: FormPost | None = None) -> GmailReader | None:
    if not (settings.gmail_client_id and settings.gmail_client_secret and settings.gmail_refresh_token):
        return None

    def access_token() -> str:
        return refresh_access_token(settings.gmail_client_id, settings.gmail_client_secret,
                                    settings.gmail_refresh_token, post=post)
    return GmailReader(call=gmail_call(access_token), label=settings.gmail_label)


def extract_command(binary: str, model: str) -> list[str]:
    """견적서는 거래처가 쓴 글이다. 읽기만 하게 하고 셸·쓰기·네트워크는 막는다."""
    return [binary, "-p", "--output-format", "json", "--model", model, "--allowedTools", "Read",
            "--disallowedTools", DENIED_TOOLS + ",Glob,Grep"]


def parse_answer(stdout: str) -> dict | None:
    text, decoder, found = _final_message(stdout), json.JSONDecoder(), None
    pos = text.find("{")
    while pos >= 0:
        try:
            data, end = decoder.raw_decode(text, pos)
        except ValueError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(data, dict) and "lines" in data:
            found = data
        pos = text.find("{", end)
    return found


def claude_invoker(settings: Settings) -> Invoke:
    binary = claude_bin(settings, Path.home())
    env = _environment(settings.operator_oauth_token)

    def invoke(prompt: str, workdir: str) -> tuple[dict | None, str | None]:
        try:
            proc = subprocess.run(extract_command(binary, settings.rnbd_extract_model), input=prompt, env=env,
                                  cwd=workdir, capture_output=True, text=True,
                                  timeout=settings.rnbd_extract_timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            return None, f"{settings.rnbd_extract_timeout_minutes}분 제한 초과"
        except OSError as exc:
            return None, f"claude 실행 불가: {exc}"
        error = _cli_error(proc.stdout, proc.stderr, proc.returncode)
        if error:
            return None, error
        answer = parse_answer(proc.stdout)
        return (answer, None) if answer is not None else (None, "답에서 lines 가 있는 JSON 을 찾지 못했습니다")
    return invoke


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    reader = reader_from(settings)
    store = Path(settings.quote_store_dir).expanduser()
    work = Path(settings.operator_state_dir).expanduser().parent / "quote-work"
    invoke = claude_invoker(settings)
    sessions = make_sessionmaker(settings.database_url)
    if reader is None:
        log.warning("HUB_GMAIL_* 가 없어 견적 수신함을 끈 채로 대기합니다")
    while True:
        if reader is not None:
            try:
                with sessions() as db:
                    added = ingest(db, reader, store, datetime.now(timezone.utc))
                if added:
                    log.info("견적 메일 %d 건을 등록했습니다", added)
            except Exception:  # keep the inbox alive; the next cycle retries
                log.exception("견적 수신함 주기 실패")
        try:
            with sessions() as db:
                done = extract_pending(db, invoke, work, settings.rnbd_extract_model, datetime.now(timezone.utc))
            if done:
                log.info("견적 %d 건에서 품목을 뽑았습니다", done)
        except Exception:
            log.exception("견적 추출 주기 실패")
        time.sleep(settings.inbox_every_seconds if reader is not None else _IDLE_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
