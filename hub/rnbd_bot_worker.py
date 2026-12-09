"""R&BD AI 승인 봇 프로세스: 오래된 요청을 만료시키고, 새 요청을 보내고, 버튼 응답을 처리한다."""
import logging
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from hub.config import Settings
from hub.db.rnbd import ActionApproval
from hub.db.session import make_sessionmaker
from hub.services import rnbd_approvals as ap
from hub.services.rnbd_telegram import RnbdBot, parse_approver_ids

log = logging.getLogger(__name__)
_IDLE_SECONDS = 60
_ERROR_BACKOFF_SECONDS = 15


def bot_from(settings: Settings) -> RnbdBot | None:
    if not settings.rnbd_telegram_bot_token or not settings.rnbd_telegram_chat_id:
        return None
    approvers = parse_approver_ids(settings.rnbd_telegram_approver_ids)
    if not approvers:
        raise ValueError("HUB_RNBD_TELEGRAM_APPROVER_IDS 가 비어 있으면 아무도 승인할 수 없습니다")
    return RnbdBot(settings.rnbd_telegram_bot_token.strip(), settings.rnbd_telegram_chat_id.strip(), approvers)


def cycle(db: Session, bot: RnbdBot, offset: int, now: datetime,
          max_age: timedelta = timedelta(days=3), clock: Callable[[], datetime] | None = None) -> int:
    ap.expire_stale(db, now, max_age)
    ap.retry_approved(db, ap.default_executors(), now)
    unsent = db.scalars(select(ActionApproval).where(ActionApproval.status == "pending",
                                                     ActionApproval.telegram_message_id.is_(None))
                        .order_by(ActionApproval.id)).all()
    for approval in unsent:
        try:
            bot.send_request(db, approval)
        except Exception:  # 한 건이 보내지지 않아도 다른 요청과 버튼 처리는 계속한다
            db.rollback()
            log.exception("승인 요청 %s 을(를) 텔레그램으로 보내지 못했습니다", approval.id)
    return bot.poll_once(db, offset, ap.default_executors(), now, clock)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings()
    bot = bot_from(settings)
    sessions, offset = make_sessionmaker(settings.database_url), 0
    max_age = timedelta(days=settings.rnbd_approval_max_age_days)
    if bot is None:
        log.warning("HUB_RNBD_TELEGRAM_BOT_TOKEN/CHAT_ID 가 없어 승인 봇을 끈 채로 대기합니다")
    while True:
        if bot is None:
            time.sleep(_IDLE_SECONDS)
            continue
        try:
            with sessions() as db:
                offset = cycle(db, bot, offset, datetime.now(timezone.utc), max_age, clock=lambda: datetime.now(timezone.utc))
        except Exception:  # keep the bot alive; getUpdates resends unconfirmed presses
            log.exception("rnbd bot cycle failed")
            time.sleep(_ERROR_BACKOFF_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
