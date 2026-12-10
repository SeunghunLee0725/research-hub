"""C-3 견적 비교: 같은 품목의 과거 단가·다른 거래처 단가와 대조하고, 선택안과 긴 납기를 표시한다."""
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hub.db.rnbd_quotes import Quote, QuoteLine
from hub.main import create_app
from hub.services import rnbd_compare
from hub.services.rnbd_extract import Extraction, _warnings
from tests.conftest import ADMIN_PASSWORD, NOW


def _quote(db, n, supplier, lines, status="extracted", days_ago=0):
    q = Quote(gmail_message_id=f"m{n}", from_addr="s@v.example", subject=f"견적 {n}",
              received_at=NOW - timedelta(days=days_ago), status=status, supplier_name=supplier, extraction={})
    db.add(q)
    db.flush()
    for no, (name, price, extra) in enumerate(lines, start=1):
        db.add(QuoteLine(quote_id=q.id, line_no=no, item_name=name, unit_price=price, currency=extra.get("currency", "KRW"),
                         kind=extra.get("kind", "item"), option_label=extra.get("option_label", extra.get("option")),
                         lead_time_days=extra.get("lead"), source_ref="a.pdf p1"))
    db.commit()
    return q


def test_item_key_ignores_case_spacing_and_punctuation():
    assert rnbd_compare.item_key("PowerEdge R6715 서버") == rnbd_compare.item_key("poweredge-r6715  서버")
    assert rnbd_compare.item_key("Rail Kit") != rnbd_compare.item_key("Rail Kit 2")


def test_history_finds_same_item_in_other_quotes_only(db):
    old = _quote(db, 1, "리안시스템", [("PowerEdge R6715 서버", Decimal("54349000"), {})], days_ago=30)
    _quote(db, 2, "다른곳", [("PowerEdge R6715 서버", Decimal("60000000"), {"currency": "USD"})], days_ago=20)
    _quote(db, 3, "제외", [("PowerEdge R6715 서버", Decimal("1"), {})], status="no_quote", days_ago=10)
    new = _quote(db, 4, "리안시스템", [("poweredge r6715 서버", Decimal("63031500"), {}),
                                    ("poweredge r6715 서버", Decimal("63031500"), {})])
    result = rnbd_compare.compare_quote(db, new, price_tolerance=Decimal("0.2"), lead_time_warn_days=56)
    first = result[new_lines(db, new)[0].id]
    assert [(h.quote_id, h.unit_price) for h in first.history] == [(old.id, Decimal("54349000"))]
    assert any("16%" in f for f in first.flags) is False  # 허용 범위(20%) 안
    assert first.median == Decimal("54349000")


def new_lines(db, q):
    return db.query(QuoteLine).filter_by(quote_id=q.id).order_by(QuoteLine.line_no).all()


def test_flags_price_above_past_median_and_cheaper_supplier(db):
    _quote(db, 1, "가게A", [("MOX 센서", Decimal("10000"), {})], days_ago=40)
    _quote(db, 2, "가게B", [("MOX 센서", Decimal("9000"), {})], days_ago=20)
    new = _quote(db, 3, "가게C", [("MOX 센서", Decimal("13000"), {})])
    cmp = rnbd_compare.compare_quote(db, new, price_tolerance=Decimal("0.2"), lead_time_warn_days=56)
    flags = cmp[new_lines(db, new)[0].id].flags
    assert any("과거 단가 중앙값 9,500" in f and "37% 높음" in f for f in flags)
    assert any("가게B" in f and "9,000" in f for f in flags)


def test_lower_price_is_noted_not_flagged_as_risk(db):
    _quote(db, 1, "가게A", [("MOX 센서", Decimal("10000"), {})], days_ago=40)
    new = _quote(db, 2, "가게A", [("MOX 센서", Decimal("7000"), {})])
    cmp = rnbd_compare.compare_quote(db, new, price_tolerance=Decimal("0.2"), lead_time_warn_days=56)
    line = cmp[new_lines(db, new)[0].id]
    assert line.flags == []
    assert any("30% 낮음" in n for n in line.notes)


def test_long_or_missing_lead_time(db):
    new = _quote(db, 1, "가게", [("장비", Decimal("1"), {"lead": 70}), ("부품", Decimal("1"), {"lead": 14}),
                               ("물류비", Decimal("1"), {"kind": "fee"})])
    cmp = rnbd_compare.compare_quote(db, new, price_tolerance=Decimal("0.2"), lead_time_warn_days=56)
    lines = new_lines(db, new)
    assert any("납기 70일" in f for f in cmp[lines[0].id].flags)
    assert cmp[lines[1].id].flags == []
    assert cmp[lines[2].id].flags == []  # 부대비용은 단가·납기 비교 대상이 아니다


def test_option_totals_are_shown_separately(db):
    new = _quote(db, 1, "사람", [("본체 2대", Decimal("1"), {"option_label": "2대 구성"}),
                               ("본체 3대", Decimal("1"), {"option_label": "3대 구성"}), ("물류비", Decimal("1"), {"kind": "fee"})])
    for line, amount in zip(new_lines(db, new), ("19000000", "28500000", "200000")):
        line.amount = Decimal(amount)
    db.commit()
    totals = rnbd_compare.option_totals(new_lines(db, new))
    assert totals == {"2대 구성": Decimal("19200000"), "3대 구성": Decimal("28700000")}
    assert rnbd_compare.option_totals(new_lines(db, new)[2:]) == {}


def test_extraction_accepts_option_and_total_check_uses_one_option():
    base = {"supplier_name": "사람", "total_excl_vat": "19200000", "lines": [
        {"item_name": "본체", "qty": "2", "unit_price": "9500000", "amount": "19000000", "option_label": "2대 구성", "source_ref": "a.pdf"},
        {"item_name": "본체", "qty": "3", "unit_price": "9500000", "amount": "28500000", "option_label": "3대 구성", "source_ref": "a.pdf"},
        {"kind": "fee", "item_name": "물류비", "amount": "200000", "source_ref": "a.pdf"}]}
    assert not any("합계" in w for w in _warnings(Extraction.model_validate(base)))
    wrong = {**base, "total_excl_vat": "47700000"}  # 두 안을 다 더한 값은 문서 합계로 맞지 않다고 본다
    assert any("합계" in w for w in _warnings(Extraction.model_validate(wrong)))
    with pytest.raises(ValidationError):
        Extraction.model_validate({**base, "lines": [{**base["lines"][0], "option_label": "x" * 101}]})


def test_detail_page_shows_comparison(db, settings):
    _quote(db, 1, "가게A", [("MOX 센서", Decimal("10000"), {})], days_ago=40)
    new = _quote(db, 2, "가게C", [("MOX 센서", Decimal("13000"), {"option": "A안"})])
    with TestClient(create_app(settings)) as c:
        c.post("/login", data={"password": ADMIN_PASSWORD})
        page = c.get(f"/rnbd/quotes/{new.id}").text
    assert "과거 단가 중앙값 10,000" in page and "30% 높음" in page
    assert "가게A" in page and "A안" in page
