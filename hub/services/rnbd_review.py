"""견적 검토: 사람이 추출된 줄을 원본과 대조해 맞음/틀림을 남긴다. 모든 줄을 본 견적이 C-2 평가셋이 된다."""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hub.db.rnbd_quotes import LINE_REVIEWS, Quote, QuoteLine

EVAL_TARGET = 20
_NOTE_MAX = 1000


@dataclass(frozen=True)
class Evaluation:
    quotes: int
    lines: int
    wrong_lines: int
    quotes_with_errors: int
    target: int = EVAL_TARGET

    @property
    def passed(self) -> bool:
        return self.quotes >= self.target and self.wrong_lines == 0


def quote_lines(db: Session, quote_id: int) -> list[QuoteLine]:
    return list(db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote_id).order_by(QuoteLine.line_no)))


def record_review(db: Session, quote: Quote, decisions: Mapping[int, tuple[str, str]], now: datetime) -> int:
    """이 견적의 줄에 대한 판단만 반영한다. 모든 줄이 판단되면 견적을 reviewed 로 둔다. 반영한 줄 수를 돌려준다."""
    lines = quote_lines(db, quote.id)
    changed = 0
    for line in lines:
        decision = decisions.get(line.id)
        if decision is None or decision[0] not in LINE_REVIEWS:
            continue
        verdict, note = decision
        line.review, line.review_note, line.reviewed_at = verdict, (note.strip()[:_NOTE_MAX] or None), now
        changed += 1
    if lines and all(line.review for line in lines) and quote.status == "extracted":
        quote.status = "reviewed"
    db.commit()
    return changed


def evaluation(db: Session) -> Evaluation:
    """모든 줄이 검토된 견적만 센다."""
    per_quote = (select(QuoteLine.quote_id,
                        func.count().label("lines"),
                        func.count().filter(QuoteLine.review == "wrong").label("wrong"),
                        func.count().filter(QuoteLine.review.is_(None)).label("open"))
                 .group_by(QuoteLine.quote_id).subquery())
    done = select(per_quote).where(per_quote.c.open == 0).subquery()
    row = db.execute(select(func.count(), func.coalesce(func.sum(done.c.lines), 0),
                            func.coalesce(func.sum(done.c.wrong), 0),
                            func.count().filter(done.c.wrong > 0))).one()
    return Evaluation(quotes=row[0], lines=int(row[1]), wrong_lines=int(row[2]), quotes_with_errors=row[3])
