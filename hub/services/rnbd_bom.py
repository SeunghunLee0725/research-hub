"""D-4 작업용 BOM. BOM 분석 문서(마크다운)의 제품 표를 옮기고, ERP 품목·BOM 화면에 옮겨 적을 표를 만든다.

ERP 품목: 품목코드(60자) · 품명(160자) · 유형(PURCHASED/SUBASSEMBLY/FINISHED_GOOD/CONSUMABLE) · 단위(10자).
ERP BOM: 대상 품목 하나에 구성 품목·수량·단위. R&BD AI 는 ERP 에 쓰지 않는다.
"""
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from hub.db.rnbd import Product, WorkBomLine
from hub.services.rnbd_compare import money

# 부품이 아니라 비용인 줄. 작업용 BOM 에 넣지 않고 건너뛴 목록으로 알린다.
_NOT_PARTS = ("인건비", "시험비", "인증", "합계", "예비비", "최종 BOM")
_QTY = re.compile(r"^(\d+(?:\.\d+)?)\s*([A-Za-z]*)$")


class BomError(ValueError):
    pass


@dataclass(frozen=True)
class BomRow:
    category: str
    part_name: str
    qty: Decimal
    unit: str
    unit_price: Decimal | None


@dataclass(frozen=True)
class Parsed:
    rows: list[BomRow]
    skipped: list[str]


@dataclass(frozen=True)
class ErpItem:
    item_code: str
    name: str
    item_type: str
    uom: str


@dataclass(frozen=True)
class ErpBomLine:
    item_code: str
    quantity: Decimal
    uom: str


@dataclass(frozen=True)
class ErpSheet:
    product_item: ErpItem
    items: list[ErpItem]
    bom: list[ErpBomLine]


def _clean(cell: str) -> str:
    return cell.replace("**", "").strip()


def _section(text: str, name: str) -> list[str]:
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("#") and name in ln), None)
    if start is None:
        raise BomError(f"「{name}」 제목을 찾지 못했습니다")
    out = []
    for ln in lines[start + 1:]:
        if ln.startswith("#"):
            break
        out.append(ln)
    return out


def _price(cell: str) -> Decimal | None:
    try:
        return Decimal(re.sub(r"[^\d.]", "", cell)) if re.search(r"\d", cell) else None
    except InvalidOperation:
        return None


def parse_markdown(text: str, section: str) -> Parsed:
    rows, skipped = [], []
    for ln in _section(text, section):
        cells = [_clean(c) for c in ln.strip().strip("|").split("|")]
        if not ln.lstrip().startswith("|") or len(cells) < 4 or set(cells[0]) <= set("-: ") or cells[0] == "카테고리":
            continue
        category, part, qty_cell, price_cell = cells[:4]
        match = _QTY.match(qty_cell)
        if any(word in category for word in _NOT_PARTS) or match is None:
            if part or qty_cell not in ("", "—"):
                skipped.append(category)
            continue
        # 부품 칸만으로는 무엇인지 모를 때가 많다(「5A 전원」, 「80mm DC」). 분류를 앞에 붙인다
        name = category if part in ("", "—", "-") else f"{category} {part}"
        rows.append(BomRow(category=category, part_name=name[:200], qty=Decimal(match.group(1)),
                           unit=(match.group(2) or "EA").upper()[:16], unit_price=_price(price_cell)))
    if not rows:
        raise BomError(f"「{section}」 아래에서 부품 표를 찾지 못했습니다")
    return Parsed(rows, skipped)


def import_rows(db: Session, product: Product, rows: list[BomRow], *, source: str) -> int:
    """작업용 BOM 을 이 행들로 바꾼다. 분석 단가와 출처는 비고에 남긴다."""
    db.execute(delete(WorkBomLine).where(WorkBomLine.product_id == product.id))
    for no, row in enumerate(rows, start=1):
        price = f" · 분석 단가 {money(row.unit_price)}원" if row.unit_price is not None else ""
        db.add(WorkBomLine(product_id=product.id, line_no=no, part_name=row.part_name, qty=row.qty, unit=row.unit,
                           notes=f"분류 {row.category}{price} · 출처 {source}"))
    db.commit()
    return len(rows)


def code_prefix(product: Product) -> str:
    words = [w for w in re.split(r"[\s\-_]+", product.name) if w]
    prefix = "".join(w[0] for w in words if w[0].isascii() and w[0].isalnum()).upper()
    return prefix or product.slug.upper()[:6]


def _item_type(line: WorkBomLine) -> str:
    text = f"{line.part_name} {line.notes or ''}"
    if "PCBA" in text:
        return "SUBASSEMBLY"
    if "가스" in text:
        return "CONSUMABLE"
    return "PURCHASED"


def erp_sheet(db: Session, product: Product) -> ErpSheet:
    prefix = code_prefix(product)
    lines = list(db.scalars(select(WorkBomLine).where(WorkBomLine.product_id == product.id)
                            .order_by(WorkBomLine.line_no)))
    items = [ErpItem(f"{prefix}-{ln.line_no:03d}", ln.part_name[:160], _item_type(ln), ln.unit[:10]) for ln in lines]
    bom = [ErpBomLine(item.item_code, ln.qty, item.uom) for item, ln in zip(items, lines)]
    return ErpSheet(ErpItem(f"{prefix}-000", product.name[:160], "FINISHED_GOOD", "EA"), items, bom)
