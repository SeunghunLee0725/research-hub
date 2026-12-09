"""R&BD AI 견적 수신함 프로세스: 몇 분마다 「견적」 라벨 메일을 가져와 견적으로 등록한다."""
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from hub.config import Settings
from hub.db.session import make_sessionmaker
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


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    reader = reader_from(settings)
    store = Path(settings.quote_store_dir).expanduser()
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
        time.sleep(settings.inbox_every_seconds if reader is not None else _IDLE_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
