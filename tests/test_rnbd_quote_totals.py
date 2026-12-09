"""견적 줄 구분(품목·할인·부대비용), 문서 합계 대조, 견적 없는 메일."""
import json
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from hub.db.rnbd_quotes import QuoteLine
from hub.services.rnbd_extract import extract_pending
from tests.conftest import NOW, TEST_DATABASE_URL
from tests.test_rnbd_extract import GOOD, _invoker, _quote


def _line(**kw):
    return {**GOOD["lines"][0], **kw}


DISCOUNTED = {
    "supplier_name": "사람인터내셔널", "has_quote": True,
    "total_excl_vat": "1150000", "total_incl_vat": "1265000",
    "lines": [
        _line(),
        _line(kind="discount", item_name="Special DC", qty="1", unit_price="-100000", amount="-100000",
              source_ref="quote.pdf p1 표1 2행"),
        _line(kind="fee", item_name="물류비", qty="1", unit_price="50000", amount="50000", source_ref="quote.pdf p1 표1 3행"),
    ],
}


def _run(db, tmp_path, answer):
    quote = _quote(db, tmp_path)
    extract_pending(db, _invoker(answer=answer), tmp_path / "work", "claude-x", NOW)
    db.refresh(quote)
    return quote


def test_discount_lines_may_be_negative_and_keep_their_kind(db, tmp_path):
    quote = _run(db, tmp_path, DISCOUNTED)
    assert quote.status == "extracted", quote.error
    kinds = [(line.kind, line.amount) for line in db.query(QuoteLine).order_by(QuoteLine.line_no)]
    assert kinds == [("item", Decimal("1200000")), ("discount", Decimal("-100000")), ("fee", Decimal("50000"))]
    assert quote.extraction["warnings"] == []
    assert quote.extraction["total_excl_vat"] == "1150000"


@pytest.mark.parametrize("bad", [_line(unit_price="-1", amount="-100"), _line(kind="fee", amount="-1"),
                                 _line(kind="rebate")])
def test_only_discount_lines_may_be_negative(db, tmp_path, bad):
    quote = _run(db, tmp_path, {"has_quote": True, "lines": [bad]})
    assert quote.status == "failed"


def test_lines_that_do_not_add_up_to_the_document_total_are_flagged(db, tmp_path):
    off = json.loads(json.dumps(DISCOUNTED))
    off["total_excl_vat"] = "1250000"
    quote = _run(db, tmp_path, off)
    assert quote.status == "extracted"
    assert quote.extraction["warnings"] == ["줄 합계 1150000 ≠ 문서 합계(VAT 별도) 1250000"]


def test_without_a_document_total_nothing_is_compared(db, tmp_path):
    quote = _run(db, tmp_path, {**DISCOUNTED, "total_excl_vat": None, "total_incl_vat": None})
    assert quote.extraction["warnings"] == []


def test_vat_inclusive_lines_are_compared_with_the_vat_inclusive_total(db, tmp_path):
    lines = [_line(vat_included=True, amount="1200000")]
    quote = _run(db, tmp_path, {"has_quote": True, "total_excl_vat": None, "total_incl_vat": "1300000", "lines": lines})
    assert quote.extraction["warnings"] == ["줄 합계 1200000 ≠ 문서 합계(VAT 포함) 1300000"]


def test_a_mail_without_a_quote_is_no_quote_not_failed(db, tmp_path):
    quote = _run(db, tmp_path, {"has_quote": False, "lines": []})
    assert quote.status == "no_quote" and quote.error is None and db.query(QuoteLine).count() == 0


def test_has_quote_with_no_lines_still_fails(db, tmp_path):
    assert _run(db, tmp_path, {"has_quote": True, "lines": []}).status == "failed"


def test_database_refuses_a_negative_item_line(db, tmp_path):
    quote = _quote(db, tmp_path)
    db.add(QuoteLine(quote_id=quote.id, line_no=1, kind="item", item_name="x", amount=Decimal("-1"), currency="KRW",
                     source_ref="p1"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_database_accepts_a_negative_discount_line(db, tmp_path):
    quote = _quote(db, tmp_path)
    db.add(QuoteLine(quote_id=quote.id, line_no=1, kind="discount", item_name="DC", unit_price=Decimal("-5"),
                     amount=Decimal("-10"), currency="KRW", source_ref="p1"))
    db.commit()
    quote.status = "no_quote"
    db.commit()


def test_migration_0019_downgrades_and_upgrades(engine):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(cfg, "0018")
    try:
        assert "kind" not in {c["name"] for c in inspect(engine).get_columns("quote_lines")}
    finally:
        command.upgrade(cfg, "head")
    assert "kind" in {c["name"] for c in inspect(engine).get_columns("quote_lines")}


def test_long_server_specs_fit(db, tmp_path):
    quote = _run(db, tmp_path, {"has_quote": True, "lines": [_line(spec="x" * 1500)]})
    assert quote.status == "extracted", quote.error


def test_specs_are_still_capped(db, tmp_path):
    assert _run(db, tmp_path, {"has_quote": True, "lines": [_line(spec="x" * 2001)]}).status == "failed"


def test_a_source_given_by_the_work_folder_name_is_stored_under_the_original_name(db, tmp_path):
    quote = _run(db, tmp_path, {"has_quote": True, "lines": [_line(source_ref="attachment-1.pdf p2 표1 3행")]})
    assert quote.status == "extracted", quote.error
    assert db.query(QuoteLine).one().source_ref == "quote.pdf p2 표1 3행"
    assert quote.extraction["lines"][0]["source_ref"] == "quote.pdf p2 표1 3행"


def test_prompt_counts_a_price_in_the_mail_body_as_a_quote(db, tmp_path):
    from hub.services.rnbd_extract import build_prompt, prepare_workdir
    _, files = prepare_workdir(_quote(db, tmp_path), tmp_path / "work")
    assert "금액이 하나라도" in build_prompt(files)


def test_a_decomposed_korean_file_name_matches_the_source_claude_writes(db, tmp_path):
    import unicodedata
    nfd = unicodedata.normalize("NFD", "외주용역계약서(포플스).pdf")
    quote = _quote(db, tmp_path, files=((nfd, b"%PDF"),))
    extract_pending(db, _invoker(answer={"has_quote": True, "lines": [_line(source_ref="외주용역계약서(포플스).pdf p1")]}),
                    tmp_path / "work", "claude-x", NOW)
    db.refresh(quote)
    assert quote.status == "extracted", quote.error
