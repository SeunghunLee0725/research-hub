"""C-4 구매신청 작성 자료. ERP 구매신청 화면의 입력 순서대로 견적을 옮겨, 담당자가 그대로 옮겨 적게 한다.

ERP 화면: 구매 건명(200자) · 신청 날짜 · 줄마다 품명(200자) · 단위(20자) · 수량(>0) · 단가(음수 불가)
· 용도·비고(300자), 그리고 첨부. ERP 에 쓰지는 않는다(R&BD AI 는 ERP 를 읽기만 한다).
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from hub.services.rnbd_compare import money

TITLE_MAX, NAME_MAX, UOM_MAX, NOTE_MAX = 200, 200, 20, 300


@dataclass(frozen=True)
class DraftRow:
    item_name: str
    uom: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    note: str


@dataclass(frozen=True)
class Draft:
    title: str
    requested_at: date
    rows: list[DraftRow]
    total: Decimal
    options: list[str]
    option: str | None
    warnings: list[str]


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


def _row(line, supplier: str | None, received: date, warnings: list[str], no: int) -> DraftRow:
    qty = line.qty if line.qty is not None else Decimal(1)
    price = line.unit_price if line.unit_price is not None else (line.amount or Decimal(0))
    amount = line.amount if line.amount is not None else qty * price
    if len(line.item_name) > NAME_MAX:
        warnings.append(f"{no}행 품명이 {NAME_MAX}자를 넘어 잘랐습니다")
    uom = line.unit or ("식" if line.kind == "fee" else "")
    parts = [f"규격 {line.spec}" if line.spec else "", f"{supplier or '거래처'} 견적 {received:%Y-%m-%d} ({line.source_ref})"]
    return DraftRow(item_name=_cut(line.item_name, NAME_MAX), uom=_cut(uom, UOM_MAX), quantity=qty, unit_price=price,
                    amount=amount, note=_cut(" · ".join(p for p in parts if p), NOTE_MAX))


def _title(supplier: str | None, rows: list[DraftRow]) -> str:
    if not rows:
        return ""
    head = " ".join(p for p in (supplier, rows[0].item_name) if p)
    more = f" 외 {len(rows) - 1}건" if len(rows) > 1 else ""
    return _cut(f"{head}{more} 구매", TITLE_MAX)


def draft(quote, lines: Sequence, *, option: str | None, today: date) -> Draft:
    options = list(dict.fromkeys(ln.option_label for ln in lines if ln.option_label))
    warnings: list[str] = []
    if options and option not in options:
        warnings.append("이 견적은 하나만 고르는 선택안이 있습니다. 선택안을 고르면 표가 만들어집니다")
        return Draft("", today, [], Decimal(0), options, None, warnings)
    chosen = [ln for ln in lines if ln.option_label in (None, option)]
    received = quote.received_at.date()
    rows = [_row(ln, quote.supplier_name, received, warnings, no)
            for no, ln in enumerate((ln for ln in chosen if ln.kind != "discount"), start=1)]
    discount = sum((ln.amount or Decimal(0) for ln in chosen if ln.kind == "discount"), Decimal(0))
    if discount:
        warnings.append(f"할인 {money(discount)}원이 있습니다. ERP 단가는 음수를 받지 않으니 해당 품목 단가에 나눠 반영하세요")
    currencies = sorted({ln.currency for ln in chosen} - {"KRW"})
    if currencies:
        warnings.append(f"{', '.join(currencies)} 금액이 있습니다. ERP 단가는 원화로 적으니 환율을 적용해 바꿔 적으세요")
    if any(ln.vat_included is True for ln in chosen):
        warnings.append("VAT 포함 금액인 줄이 있습니다. ERP 단가에 공급가(VAT 별도)를 적을지 확인하세요")
    total = sum((r.amount for r in rows), Decimal(0)) + discount
    return Draft(_title(quote.supplier_name, rows), today, rows, total, options, option, warnings)
