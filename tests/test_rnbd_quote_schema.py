"""견적 작업공간: 메일 한 통이 견적 한 건이고, 첨부 원본과 추출된 라인이 그 아래에 붙는다."""
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from hub.db.rnbd import Product, WorkBomLine
from hub.db.rnbd_quotes import Quote, QuoteAttachment, QuoteLine
from tests.conftest import NOW, TEST_DATABASE_URL


def _quote(db, message_id="m-1", **kw):
    quote = Quote(gmail_message_id=message_id, from_addr="sales@vendor.example", subject="견적서 송부",
                  received_at=NOW, **kw)
    db.add(quote)
    db.commit()
    return quote


def test_a_mail_is_registered_once(db):
    _quote(db)
    db.add(Quote(gmail_message_id="m-1", from_addr="x", subject="y", received_at=NOW))
    with pytest.raises(IntegrityError):
        db.commit()


def test_quote_status_is_constrained(db):
    db.add(Quote(gmail_message_id="m-2", from_addr="x", subject="y", received_at=NOW, status="paid"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_an_attachment_is_kept_once_per_quote_by_content(db):
    quote = _quote(db)
    db.add(QuoteAttachment(quote_id=quote.id, filename="q.pdf", mime_type="application/pdf",
                           sha256="a" * 64, size_bytes=10, stored_path="/q/aa.pdf"))
    db.commit()
    db.add(QuoteAttachment(quote_id=quote.id, filename="copy.pdf", mime_type="application/pdf",
                           sha256="a" * 64, size_bytes=10, stored_path="/q/aa.pdf"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_line_amounts_cannot_be_negative(db):
    quote = _quote(db)
    db.add(QuoteLine(quote_id=quote.id, line_no=1, item_name="MOX 센서", unit_price=Decimal("-1"),
                     currency="KRW", source_ref="p1 표1 1행"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_line_needs_a_source_reference(db):
    quote = _quote(db)
    db.add(QuoteLine(quote_id=quote.id, line_no=1, item_name="MOX 센서", unit_price=Decimal("12000"),
                     currency="KRW", source_ref=""))
    with pytest.raises(IntegrityError):
        db.commit()


def test_currency_is_a_three_letter_code(db):
    quote = _quote(db)
    db.add(QuoteLine(quote_id=quote.id, line_no=1, item_name="x", unit_price=Decimal("1"),
                     currency="won", source_ref="p1"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_deleting_a_quote_removes_its_attachments_and_lines(db):
    quote = _quote(db)
    db.add_all([QuoteAttachment(quote_id=quote.id, filename="q.pdf", mime_type="application/pdf",
                                sha256="b" * 64, size_bytes=1, stored_path="/q/b.pdf"),
                QuoteLine(quote_id=quote.id, line_no=1, item_name="x", unit_price=Decimal("1"),
                          currency="KRW", source_ref="p1")])
    db.commit()
    db.delete(quote)
    db.commit()
    assert db.query(QuoteAttachment).count() == 0 and db.query(QuoteLine).count() == 0


def test_a_line_can_point_at_a_bom_line_and_survives_its_removal(db):
    product = Product(slug="qlab-pro", name="Q-Lab Pro")
    db.add(product)
    db.commit()
    bom = WorkBomLine(product_id=product.id, line_no=1, part_name="MOX 센서", qty=Decimal("2"), unit="ea")
    db.add(bom)
    quote = _quote(db, product_id=product.id)
    line = QuoteLine(quote_id=quote.id, line_no=1, item_name="MOX", unit_price=Decimal("1"), currency="KRW",
                     source_ref="p1", bom_line_id=bom.id)
    db.add(line)
    db.commit()
    db.delete(bom)
    db.commit()
    db.expire_all()
    assert db.get(QuoteLine, line.id).bom_line_id is None


def test_migration_0018_downgrades_and_upgrades(engine):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(cfg, "0017")
    try:
        assert {"quotes", "quote_attachments", "quote_lines"}.isdisjoint(inspect(engine).get_table_names())
    finally:
        command.upgrade(cfg, "head")
    assert {"quotes", "quote_attachments", "quote_lines"} <= set(inspect(engine).get_table_names())
