"""C-4 구매신청 작성 자료: ERP 구매신청 화면의 입력 순서(건명·신청 날짜·품명·단위·수량·단가·용도/비고)대로 견적을 옮긴다."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as L

from fastapi.testclient import TestClient

from hub.db.rnbd_quotes import Quote, QuoteAttachment, QuoteLine
from hub.main import create_app
from hub.services.rnbd_purchase import draft
from tests.conftest import ADMIN_PASSWORD, NOW

TODAY = date(2026, 12, 10)


def line(name, qty=None, price=None, amount=None, **kw):
    base = dict(kind="item", item_name=name, spec=None, qty=qty, unit=None, unit_price=price, amount=amount,
                currency="KRW", vat_included=False, option_label=None, source_ref="견적서.pdf p1")
    return L(**{**base, **kw})


def quote(**kw):
    return L(**{"supplier_name": "벤더전자", "subject": "Re: 견적 요청", "received_at": NOW, **kw})


def test_rows_follow_erp_form_and_total():
    d = draft(quote(), [line("MOX 센서", Decimal("100"), Decimal("12000"), Decimal("1200000"), unit="EA", spec="5V"),
                        line("물류비", amount=Decimal("50000"), kind="fee")], option=None, today=TODAY)
    assert d.title == "벤더전자 MOX 센서 외 1건 구매"
    assert d.requested_at == TODAY
    assert [(r.item_name, r.uom, r.quantity, r.unit_price, r.amount) for r in d.rows] == [
        ("MOX 센서", "EA", Decimal("100"), Decimal("12000"), Decimal("1200000")),
        ("물류비", "식", Decimal("1"), Decimal("50000"), Decimal("50000"))]
    assert d.rows[0].note.startswith("규격 5V")
    assert "벤더전자 견적" in d.rows[0].note
    assert d.total == Decimal("1250000")
    assert d.warnings == []


def test_option_picks_common_lines_and_that_option_only():
    lines = [line("본체", Decimal("2"), Decimal("9500000"), Decimal("19000000"), option_label="2대 구성"),
             line("본체", Decimal("3"), Decimal("9500000"), Decimal("28500000"), option_label="3대 구성"),
             line("물류비", amount=Decimal("200000"), kind="fee")]
    unpicked = draft(quote(), lines, option=None, today=TODAY)
    assert unpicked.rows == [] and unpicked.options == ["2대 구성", "3대 구성"]
    assert any("선택안" in w for w in unpicked.warnings)
    picked = draft(quote(), lines, option="3대 구성", today=TODAY)
    assert [r.quantity for r in picked.rows] == [Decimal("3"), Decimal("1")]
    assert picked.total == Decimal("28700000")


def test_discount_cannot_be_negative_in_erp_so_it_is_spread_into_item_price_warning():
    d = draft(quote(), [line("튜브", Decimal("2"), Decimal("829500"), Decimal("1659000")),
                        line("Special DC", Decimal("2"), Decimal("-424600"), Decimal("-849200"), kind="discount")],
              option=None, today=TODAY)
    assert [r.item_name for r in d.rows] == ["튜브"]
    assert d.total == Decimal("809800")
    assert any("할인 -849,200" in w and "단가" in w for w in d.warnings)


def test_vat_currency_and_length_warnings():
    d = draft(quote(supplier_name=None), [
        line("x" * 250, Decimal("1"), Decimal("125"), Decimal("125"), currency="USD", unit="Bottle-of-ten-thousand-pcs"),
        line("서버", Decimal("1"), Decimal("1100"), Decimal("1100"), vat_included=True)], option=None, today=TODAY)
    assert len(d.rows[0].item_name) == 200 and len(d.rows[0].uom) == 20
    assert any("USD" in w and "원화" in w for w in d.warnings)
    assert any("VAT 포함" in w for w in d.warnings)
    assert any("200자" in w for w in d.warnings)
    assert d.title.startswith("x" * 10) and len(d.title) <= 200


def test_amount_only_line_becomes_quantity_one():
    d = draft(quote(), [line("설치", amount=Decimal("300000"))], option=None, today=TODAY)
    assert (d.rows[0].quantity, d.rows[0].unit_price) == (Decimal("1"), Decimal("300000"))


def test_page_shows_draft_and_originals(db, settings, tmp_path):
    store = tmp_path / "q"
    store.mkdir()
    q = Quote(gmail_message_id="m1", from_addr="s@v.example", subject="견적", received_at=NOW, status="extracted",
              supplier_name="벤더전자", extraction={})
    db.add(q)
    db.flush()
    db.add_all([QuoteLine(quote_id=q.id, line_no=1, item_name="MOX 센서", qty=Decimal("100"), unit_price=Decimal("12000"),
                          amount=Decimal("1200000"), currency="KRW", source_ref="견적서.pdf p1"),
                QuoteAttachment(quote_id=q.id, filename="견적서.pdf", mime_type="application/pdf", sha256="a" * 64,
                                size_bytes=1, stored_path=str(store / "a.pdf"))])
    db.commit()
    with TestClient(create_app(settings.model_copy(update={"quote_store_dir": str(store)}))) as c:
        assert c.get(f"/rnbd/quotes/{q.id}/purchase-request", follow_redirects=False).status_code == 303
        c.post("/login", data={"password": ADMIN_PASSWORD})
        page = c.get(f"/rnbd/quotes/{q.id}/purchase-request").text
        detail = c.get(f"/rnbd/quotes/{q.id}").text
        assert c.get("/rnbd/quotes/999999/purchase-request").status_code == 404
    assert "벤더전자 MOX 센서 구매" in page and "1,200,000" in page and "견적서.pdf" in page
    assert f"/rnbd/quotes/{q.id}/purchase-request" in detail
