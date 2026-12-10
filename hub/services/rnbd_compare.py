"""C-3 견적 비교: 같은 품목의 과거 견적 단가, 다른 거래처 단가, 선택안별 합계, 긴 납기를 보여 준다.

품목은 이름에서 대소문자·공백·기호를 뺀 키로 맞춘다. 같은 통화의 품목 줄끼리만 비교하고,
경고는 사람이 볼 참고일 뿐 견적을 막지 않는다.
"""
import re
import statistics
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from hub.db.rnbd_quotes import Quote, QuoteLine

_COMPARED = ("extracted", "reviewed")
_NOT_KEY = re.compile(r"[\W_]+")


def item_key(name: str) -> str:
    return _NOT_KEY.sub("", unicodedata.normalize("NFC", name).casefold())


@dataclass(frozen=True)
class PastPrice:
    quote_id: int
    supplier: str | None
    received_at: datetime
    unit_price: Decimal


@dataclass(frozen=True)
class LineComparison:
    history: list[PastPrice] = field(default_factory=list)
    median: Decimal | None = None
    flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def money(value: Decimal) -> str:
    v = value.normalize()
    return f"{v:,.0f}" if v == v.to_integral_value() else f"{v:,f}"


def _pct(a: Decimal, b: Decimal) -> int:
    return round(abs(a / b - 1) * 100)


def _history(db: Session, quote: Quote) -> dict[tuple[str, str], list[PastPrice]]:
    rows = db.execute(select(QuoteLine.item_name, QuoteLine.currency, QuoteLine.unit_price, Quote.id,
                             Quote.supplier_name, Quote.received_at)
                      .join(Quote, Quote.id == QuoteLine.quote_id)
                      .where(QuoteLine.kind == "item", QuoteLine.unit_price.is_not(None), QuoteLine.unit_price > 0,
                             Quote.status.in_(_COMPARED), Quote.id != quote.id)
                      .order_by(Quote.received_at.desc())).all()
    out: dict[tuple[str, str], list[PastPrice]] = {}
    for name, currency, price, qid, supplier, at in rows:
        out.setdefault((item_key(name), currency), []).append(PastPrice(qid, supplier, at, price))
    return out


def _compare_line(line: QuoteLine, supplier: str | None, past: list[PastPrice], tolerance: Decimal,
                  lead_limit: int) -> LineComparison:
    flags, notes = [], []
    if line.lead_time_days is not None and line.lead_time_days > lead_limit:
        flags.append(f"납기 {line.lead_time_days}일(기준 {lead_limit}일 초과)")
    median = statistics.median([p.unit_price for p in past]) if past else None
    price = line.unit_price
    if median is not None and price is not None and price > 0:
        if price > median * (1 + tolerance):
            flags.append(f"과거 단가 중앙값 {money(median)}보다 {_pct(price, median)}% 높음")
        elif price < median * (1 - tolerance):
            notes.append(f"과거 단가 중앙값 {money(median)}보다 {_pct(price, median)}% 낮음")
        others = [p for p in past if p.supplier != supplier]
        cheapest = min(others, key=lambda p: p.unit_price, default=None)
        if cheapest is not None and cheapest.unit_price < price * (1 - tolerance):
            flags.append(f"{cheapest.supplier or '다른 거래처'}가 {money(cheapest.unit_price)}에 견적함"
                         f"({cheapest.received_at:%Y-%m-%d})")
    return LineComparison(history=past, median=median, flags=flags, notes=notes)


def compare_quote(db: Session, quote: Quote, *, price_tolerance: Decimal,
                  lead_time_warn_days: int) -> dict[int, LineComparison]:
    """견적의 줄 id → 비교 결과. 품목 줄만 비교하고 할인·부대비용 줄은 빈 결과다."""
    history = _history(db, quote)
    lines = db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote.id).order_by(QuoteLine.line_no))
    out = {}
    for line in lines:
        if line.kind != "item":
            out[line.id] = LineComparison()
            continue
        past = history.get((item_key(line.item_name), line.currency), [])
        out[line.id] = _compare_line(line, quote.supplier_name, past, price_tolerance, lead_time_warn_days)
    return out


def option_totals(lines: Iterable) -> dict[str, Decimal]:
    """선택안이 있으면 안마다 (공통 줄 + 그 안의 줄) 금액 합계. 선택안이 없으면 빈 dict."""
    lines = list(lines)
    common = sum((ln.amount for ln in lines if ln.option_label is None and ln.amount is not None), Decimal(0))
    totals: dict[str, Decimal] = {}
    for ln in lines:
        if ln.option_label is not None:
            totals[ln.option_label] = totals.get(ln.option_label, common) + (ln.amount or Decimal(0))
    return totals
