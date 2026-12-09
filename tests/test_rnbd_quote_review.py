"""견적 검토 화면: 사람이 줄마다 맞음/틀림을 남기고, 그 기록이 C-2 평가셋이 된다."""
import re
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from hub.db.rnbd_quotes import Quote, QuoteAttachment, QuoteLine
from hub.main import create_app
from hub.services import rnbd_review
from tests.conftest import ADMIN_PASSWORD, NOW


@pytest.fixture()
def store(tmp_path):
    return tmp_path / "quotes"


@pytest.fixture()
def quote(db, store):
    store.mkdir()
    pdf = store / "ab.pdf"
    pdf.write_bytes(b"%PDF-1.7 quote")
    q = Quote(gmail_message_id="m1", from_addr="sales@vendor.example", subject="견적서", received_at=NOW,
              status="extracted", supplier_name="벤더전자",
              extraction={"warnings": ["1행: 수량×단가 1 ≠ 금액 2"], "total_excl_vat": "1250000"})
    db.add(q)
    db.flush()
    db.add_all([
        QuoteAttachment(quote_id=q.id, filename="견적서.pdf", mime_type="application/pdf", sha256="a" * 64,
                        size_bytes=14, stored_path=str(pdf)),
        QuoteLine(quote_id=q.id, line_no=1, item_name="MOX 센서", qty=Decimal("100"), unit_price=Decimal("12000"),
                  amount=Decimal("1200000"), currency="KRW", source_ref="견적서.pdf p1 1행"),
        QuoteLine(quote_id=q.id, line_no=2, kind="fee", item_name="물류비", amount=Decimal("50000"), currency="KRW",
                  source_ref="견적서.pdf p1 2행"),
    ])
    db.commit()
    return q


@pytest.fixture()
def client(settings, store):
    with TestClient(create_app(settings.model_copy(update={"quote_store_dir": str(store)}))) as c:
        c.post("/login", data={"password": ADMIN_PASSWORD})
        yield c


def _csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def _lines(db, quote):
    return db.query(QuoteLine).filter_by(quote_id=quote.id).order_by(QuoteLine.line_no).all()


def test_pages_need_login(settings, quote):
    with TestClient(create_app(settings)) as anon:
        for path in ("/rnbd/quotes", f"/rnbd/quotes/{quote.id}", f"/rnbd/quotes/{quote.id}/files/1"):
            r = anon.get(path, follow_redirects=False)
            assert r.status_code in (303, 401), path
        assert anon.post(f"/rnbd/quotes/{quote.id}/review", data={}).status_code in (401, 403, 422)


def test_list_shows_quotes_and_evaluation_progress(client, quote):
    page = client.get("/rnbd/quotes").text
    assert "벤더전자" in page and "견적서" in page
    assert "0 / 20" in page


def test_detail_shows_lines_warnings_and_original_link(client, db, quote):
    page = client.get(f"/rnbd/quotes/{quote.id}").text
    assert "MOX 센서" in page and "1,200,000" in page and "물류비" in page
    assert "수량×단가" in page and "1,250,000" in page
    att = db.query(QuoteAttachment).one()
    assert f"/rnbd/quotes/{quote.id}/files/{att.id}" in page


def test_original_file_is_served_sandboxed(client, db, quote):
    att = db.query(QuoteAttachment).one()
    r = client.get(f"/rnbd/quotes/{quote.id}/files/{att.id}")
    assert r.status_code == 200 and r.content == b"%PDF-1.7 quote"
    assert r.headers["content-type"] == "application/pdf"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_a_file_of_another_quote_or_outside_the_store_is_not_served(client, db, quote, tmp_path):
    att = db.query(QuoteAttachment).one()
    other = Quote(gmail_message_id="m2", from_addr="x", subject="y", received_at=NOW)
    db.add(other)
    db.commit()
    assert client.get(f"/rnbd/quotes/{other.id}/files/{att.id}").status_code == 404
    secret = tmp_path / "secret.pdf"
    secret.write_bytes(b"%PDF secret")
    att.stored_path = str(secret)
    db.commit()
    assert client.get(f"/rnbd/quotes/{quote.id}/files/{att.id}").status_code == 404


def test_review_records_each_line_and_marks_the_quote_reviewed(client, db, quote):
    page = client.get(f"/rnbd/quotes/{quote.id}").text
    first, second = _lines(db, quote)
    r = client.post(f"/rnbd/quotes/{quote.id}/review", follow_redirects=False,
                    data={"csrf": _csrf(page), f"review_{first.id}": "ok", f"review_{second.id}": "wrong",
                          f"note_{second.id}": "물류비는 면제 조건"})
    assert r.status_code == 303
    db.expire_all()
    first, second = _lines(db, quote)
    assert (first.review, second.review, second.review_note) == ("ok", "wrong", "물류비는 면제 조건")
    assert first.reviewed_at is not None
    assert db.get(Quote, quote.id).status == "reviewed"


def test_partial_review_keeps_the_quote_open(client, db, quote):
    page = client.get(f"/rnbd/quotes/{quote.id}").text
    first, _ = _lines(db, quote)
    client.post(f"/rnbd/quotes/{quote.id}/review", data={"csrf": _csrf(page), f"review_{first.id}": "ok"})
    db.expire_all()
    assert db.get(Quote, quote.id).status == "extracted"


def test_review_needs_the_form_token(client, db, quote):
    first, _ = _lines(db, quote)
    r = client.post(f"/rnbd/quotes/{quote.id}/review", data={"csrf": "x", f"review_{first.id}": "ok"})
    assert r.status_code == 403


def test_review_ignores_lines_of_other_quotes(db, quote):
    other = Quote(gmail_message_id="m3", from_addr="x", subject="y", received_at=NOW, status="extracted")
    db.add(other)
    db.flush()
    stray = QuoteLine(quote_id=other.id, line_no=1, item_name="x", currency="KRW", source_ref="p1")
    db.add(stray)
    db.commit()
    rnbd_review.record_review(db, quote, {stray.id: ("wrong", "")}, NOW)
    db.refresh(stray)
    assert stray.review is None


def test_database_only_takes_ok_or_wrong(db, quote):
    line = _lines(db, quote)[0]
    line.review = "maybe"
    with pytest.raises(IntegrityError):
        db.commit()


def test_evaluation_summary_counts_fully_reviewed_quotes(db, quote):
    first, second = _lines(db, quote)
    rnbd_review.record_review(db, quote, {first.id: ("ok", ""), second.id: ("wrong", "금액 틀림")},
                              datetime(2026, 12, 10, tzinfo=timezone.utc))
    summary = rnbd_review.evaluation(db)
    assert (summary.quotes, summary.lines, summary.wrong_lines, summary.quotes_with_errors) == (1, 2, 1, 1)
    assert summary.target == 20 and not summary.passed


def test_migration_0020_downgrades_and_upgrades(engine):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from tests.conftest import TEST_DATABASE_URL
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(cfg, "0019")
    try:
        assert "review" not in {c["name"] for c in inspect(engine).get_columns("quote_lines")}
    finally:
        command.upgrade(cfg, "head")
    assert "review" in {c["name"] for c in inspect(engine).get_columns("quote_lines")}
