"""D-4 작업용 BOM: BOM 분석 문서의 제품 표를 작업용 BOM 으로 옮기고, ERP 품목·BOM 입력표를 만든다."""
import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from hub import cli
from hub.db.rnbd import WorkBomLine
from hub.main import create_app
from hub.services import rnbd_bom, rnbd_products
from tests.conftest import ADMIN_PASSWORD

DOC = """# BOM 분석

### 3-1. **Q-Lab Pro** (프리미엄)

| 카테고리 | 부품 | 수량 | 단가 (KRW) | 소계 (KRW) |
|---|---|---|---|---|
| **BTEX/VOC** | Alphasense PID-AH2 11.7eV | 1 | 405,000 | **405,000** |
| **MCB PCBA** | 메인 캐리어 보드 (180×120mm 6L) | 1 | 108,000 | 108,000 |
| **케이블·커넥터** | 다중 분기 + B2B 50p | 1 set | 18,000 | 18,000 |
| **캘리브레이션 가스** | 벤젠/톨루엔/HCHO 표준 | 1 set | 30,000 | 30,000 |
| **인증·시험비 분담** | KCL 위탁 (LOT 분담) | — | 50,000 | 50,000 |
| **조립 인건비 (Stage 1)** | 창원 본사 | 1 | 100,000 | 100,000 |
| **부품 BOM 합계** | | | | **1,917,200** |
| **★ 최종 BOM (Stage 1)** | | | | **약 2,110,000** |

### 3-2. **Q-Lab Standard**

| 카테고리 | 부품 | 수량 | 단가 (KRW) | 소계 (KRW) |
|---|---|---|---|---|
| **TVOC** | Winsen 4R-PID | 1 | 200,000 | 200,000 |
"""


def test_parse_takes_only_the_named_section_and_skips_totals_and_services():
    parsed = rnbd_bom.parse_markdown(DOC, "Q-Lab Pro")
    assert [(r.category, r.part_name, r.qty, r.unit, r.unit_price) for r in parsed.rows] == [
        ("BTEX/VOC", "BTEX/VOC Alphasense PID-AH2 11.7eV", Decimal("1"), "EA", Decimal("405000")),
        ("MCB PCBA", "MCB PCBA 메인 캐리어 보드 (180×120mm 6L)", Decimal("1"), "EA", Decimal("108000")),
        ("케이블·커넥터", "케이블·커넥터 다중 분기 + B2B 50p", Decimal("1"), "SET", Decimal("18000")),
        ("캘리브레이션 가스", "캘리브레이션 가스 벤젠/톨루엔/HCHO 표준", Decimal("1"), "SET", Decimal("30000"))]
    assert parsed.skipped == ["인증·시험비 분담", "조립 인건비 (Stage 1)"]
    with pytest.raises(rnbd_bom.BomError):
        rnbd_bom.parse_markdown(DOC, "Q-Lab Ultra")


def test_import_replaces_lines_and_keeps_analysis_price_in_notes(db):
    p = rnbd_products.create_product(db, slug="q-lab-pro", name="Q-Lab Pro", summary=None, erp_project_id=None)
    rows = rnbd_bom.parse_markdown(DOC, "Q-Lab Pro").rows
    assert rnbd_bom.import_rows(db, p, rows, source="bom.md") == 4
    assert rnbd_bom.import_rows(db, p, rows[:2], source="bom.md") == 2
    lines = db.query(WorkBomLine).filter_by(product_id=p.id).order_by(WorkBomLine.line_no).all()
    assert [ln.line_no for ln in lines] == [1, 2]
    assert "BTEX/VOC" in lines[0].notes and "405,000" in lines[0].notes and "bom.md" in lines[0].notes


def test_erp_input_rows_follow_erp_item_and_bom_fields(db):
    p = rnbd_products.create_product(db, slug="q-lab-pro", name="Q-Lab Pro", summary=None, erp_project_id=None)
    rnbd_bom.import_rows(db, p, rnbd_bom.parse_markdown(DOC, "Q-Lab Pro").rows, source="bom.md")
    sheet = rnbd_bom.erp_sheet(db, p)
    assert sheet.product_item.item_code == "QLP-000" and sheet.product_item.item_type == "FINISHED_GOOD"
    assert [(i.item_code, i.item_type, i.uom) for i in sheet.items] == [
        ("QLP-001", "PURCHASED", "EA"), ("QLP-002", "SUBASSEMBLY", "EA"), ("QLP-003", "PURCHASED", "SET"),
        ("QLP-004", "CONSUMABLE", "SET")]
    assert all(len(i.name) <= 160 for i in sheet.items)
    assert [(b.item_code, b.quantity, b.uom) for b in sheet.bom] == [
        ("QLP-001", Decimal("1"), "EA"), ("QLP-002", Decimal("1"), "EA"), ("QLP-003", Decimal("1"), "SET"),
        ("QLP-004", Decimal("1"), "SET")]


def test_cli_import(db, settings, tmp_path, capsys):
    rnbd_products.create_product(db, slug="q-lab-pro", name="Q-Lab Pro", summary=None, erp_project_id=None)
    doc = tmp_path / "bom.md"
    doc.write_text(DOC)
    assert cli.main(["rnbd-bom-import", "q-lab-pro", str(doc), "--section", "Q-Lab Pro"], settings) == 0
    out = capsys.readouterr().out
    assert "4" in out and "인증·시험비 분담" in out
    assert cli.main(["rnbd-bom-import", "missing", str(doc), "--section", "Q-Lab Pro"], settings) == 1


def test_erp_input_page(db, settings):
    p = rnbd_products.create_product(db, slug="q-lab-pro", name="Q-Lab Pro", summary=None, erp_project_id=None)
    rnbd_bom.import_rows(db, p, rnbd_bom.parse_markdown(DOC, "Q-Lab Pro").rows, source="bom.md")
    with TestClient(create_app(settings)) as c:
        assert c.get("/rnbd/products/q-lab-pro/erp-input", follow_redirects=False).status_code == 303
        c.post("/login", data={"password": ADMIN_PASSWORD})
        page = c.get("/rnbd/products/q-lab-pro/erp-input").text
        detail = c.get("/rnbd/products/q-lab-pro").text
    for text in ("QLP-000", "FINISHED_GOOD", "QLP-002", "SUBASSEMBLY", "Alphasense PID-AH2"):
        assert text in page, text
    assert "/rnbd/products/q-lab-pro/erp-input" in detail
    assert re.search(r"405,000", detail)
