"""R&BD AI 견적 수신함 프로세스: 몇 분마다 「견적」 라벨 메일을 가져와 등록하고, Claude 로 품목을 뽑는다."""
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from hub.config import Settings
from hub.db.session import make_sessionmaker
from hub.operator_worker import DENIED_TOOLS, _cli_error, _final_message, claude_bin
from hub.services import rnbd_prd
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
    return GmailReader(call=gmail_call(access_token), label=settings.gmail_label,
                       extra_query=settings.gmail_extra_query)


def extract_command(binary: str, model: str) -> list[str]:
    """견적서는 거래처가 쓴 글이다. 읽기만 하게 하고 셸·쓰기·네트워크는 막는다."""
    return [binary, "-p", "--output-format", "json", "--model", model, "--allowedTools", "Read",
            "--disallowedTools", DENIED_TOOLS + ",Glob,Grep"]


def parse_answer(stdout: str, key: str = "lines") -> dict | None:
    text, decoder, found = _final_message(stdout), json.JSONDecoder(), None
    pos = text.find("{")
    while pos >= 0:
        try:
            data, end = decoder.raw_decode(text, pos)
        except ValueError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(data, dict) and key in data:
            found = data
        pos = text.find("{", end)
    return found


_SANDBOX_WORK = "/tmp/work"


def sandbox_command(bwrap: str, claude_real: str, home: str, workdir: str, args: list[str]) -> list[str]:
    """시스템 디렉터리만 읽기 전용으로 보이고 홈은 비어 있는 상자. 견적 사본 폴더 하나만 붙인다.

    차단 목록(DENIED_TOOLS)은 두 번째 울타리이고, 홈의 토큰·.env·다른 견적은 이 상자 안에 아예 없다.
    """
    inner = f"{home}/.local/bin/claude"
    return [bwrap, "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/bin", "/bin", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--ro-bind-try", "/sbin", "/sbin", "--ro-bind", "/etc", "/etc",
            # /etc/resolv.conf 가 systemd-resolved 의 stub 을 가리키므로 DNS 를 쓰려면 이 경로도 있어야 한다
            "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve",
            "--tmpfs", "/tmp", "--dev", "/dev", "--proc", "/proc", "--dir", home,
            "--ro-bind", claude_real, inner, "--bind", workdir, _SANDBOX_WORK, "--chdir", _SANDBOX_WORK,
            "--unshare-all", "--share-net", "--die-with-parent", "--new-session", inner, *args]


def _sandbox_env(token: str | None) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    return {**env, "CLAUDE_CODE_OAUTH_TOKEN": token} if token else env


def claude_invoker(settings: Settings, key: str = "lines") -> Invoke:
    binary = claude_bin(settings, Path.home())
    env = _sandbox_env(settings.operator_oauth_token)

    def invoke(prompt: str, workdir: str) -> tuple[dict | None, str | None]:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            return None, "bwrap(bubblewrap)이 없어 Claude 를 샌드박스 없이 돌리지 않습니다"
        command = sandbox_command(bwrap, os.path.realpath(binary), str(Path.home()), workdir,
                                  extract_command(binary, settings.rnbd_extract_model)[1:])
        try:
            proc = subprocess.run(command, input=prompt, env=env, capture_output=True, text=True,
                                  timeout=settings.rnbd_extract_timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            return None, f"{settings.rnbd_extract_timeout_minutes}분 제한 초과"
        except OSError as exc:
            return None, f"claude 실행 불가: {exc}"
        error = _cli_error(proc.stdout, proc.stderr, proc.returncode)
        if error:
            return None, error
        answer = parse_answer(proc.stdout, key)
        return (answer, None) if answer is not None else (None, f"답에서 {key} 가 있는 JSON 을 찾지 못했습니다")
    return invoke


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    reader = reader_from(settings)
    store = Path(settings.quote_store_dir).expanduser()
    work = Path(settings.operator_state_dir).expanduser().parent / "quote-work"
    invoke = claude_invoker(settings)
    prd_invoke = claude_invoker(settings, key="requirements")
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
        try:
            with sessions() as db:
                drafted = rnbd_prd.draft_pending(db, prd_invoke, datetime.now(timezone.utc), base=work)
            if drafted:
                log.info("제품 %d 개의 PRD 초안을 썼습니다", drafted)
        except Exception:
            log.exception("PRD 초안 주기 실패")
        time.sleep(settings.inbox_every_seconds if reader is not None else _IDLE_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
