"""R&BD AI 스키마: 제품, 트랙, 게이트, 요구사항, 작업용 BOM, ERP 스냅샷, 실행 승인."""
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from hub.db.models import Project
from hub.db.rnbd import (ActionApproval, ErpSnapshot, Gate, Product, ProductTrack, Requirement,
                         WorkBomLine)
from tests.conftest import TEST_DATABASE_URL

RNBD_TABLES = {"products", "product_tracks", "gates", "requirements", "work_bom_lines",
               "erp_snapshots", "action_approvals"}


def _product(db, slug="qlab-pro"):
    product = Product(slug=slug, name="Q-Lab Pro")
    db.add(product)
    db.commit()
    return product


def _project(db, slug):
    project = Project(slug=slug, name=slug, workdir=f"/srv/{slug}")
    db.add(project)
    db.commit()
    return project


def test_product_slug_is_unique(db):
    _product(db)
    db.add(Product(slug="qlab-pro", name="dup"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_product_status_is_constrained(db):
    db.add(Product(slug="x", name="x", status="shipped"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_one_project_per_track_and_a_project_belongs_to_one_product(db):
    product = _product(db)
    design = _project(db, "qlab-pro-design")
    db.add(ProductTrack(product_id=product.id, track="design", project_id=design.id))
    db.commit()

    db.add(ProductTrack(product_id=product.id, track="design", project_id=_project(db, "other").id))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    other = _product(db, "other-product")
    db.add(ProductTrack(product_id=other.id, track="fw", project_id=design.id))
    with pytest.raises(IntegrityError):
        db.commit()


def test_track_kind_is_constrained(db):
    product = _product(db)
    db.add(ProductTrack(product_id=product.id, track="ops", project_id=_project(db, "m").id))
    with pytest.raises(IntegrityError):
        db.commit()


def test_gate_codes_are_g1_to_g5_once_per_product(db):
    product = _product(db)
    db.add(Gate(product_id=product.id, code="G1"))
    db.commit()
    db.add(Gate(product_id=product.id, code="G1"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(Gate(product_id=product.id, code="G6"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_gate_passed_needs_a_time(db):
    product = _product(db)
    db.add(Gate(product_id=product.id, code="G1", status="passed"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_requirement_code_is_unique_per_product(db):
    a, b = _product(db, "a"), _product(db, "b")
    db.add_all([Requirement(product_id=a.id, code="R-001", title="감도"),
                Requirement(product_id=b.id, code="R-001", title="감도")])
    db.commit()
    db.add(Requirement(product_id=a.id, code="R-001", title="중복"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_bom_quantity_must_be_positive_and_line_numbers_unique(db):
    product = _product(db)
    db.add(WorkBomLine(product_id=product.id, line_no=1, part_name="MOX 센서", qty=Decimal("2"), unit="ea"))
    db.commit()
    db.add(WorkBomLine(product_id=product.id, line_no=2, part_name="저항", qty=Decimal("0"), unit="ea"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(WorkBomLine(product_id=product.id, line_no=1, part_name="중복", qty=Decimal("1"), unit="ea"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_deleting_a_product_removes_its_records_but_keeps_snapshots(db):
    product = _product(db)
    db.add_all([Gate(product_id=product.id, code="G1"),
                Requirement(product_id=product.id, code="R-001", title="감도"),
                WorkBomLine(product_id=product.id, line_no=1, part_name="센서", qty=Decimal("1"), unit="ea")])
    snap = ErpSnapshot(product_id=product.id, endpoint="/v1/research/budget-categories",
                       params={}, response={"items": []}, response_sha256="0" * 64, purpose="예산 대조")
    db.add(snap)
    db.commit()

    db.delete(product)
    db.commit()
    assert db.query(Gate).count() == 0
    assert db.query(Requirement).count() == 0
    assert db.query(WorkBomLine).count() == 0
    db.expire_all()
    kept = db.get(ErpSnapshot, snap.id)
    assert kept is not None and kept.product_id is None


def test_only_one_pending_approval_per_dedup_key(db):
    db.add(ActionApproval(action="gate_pass", dedup_key="gate:1", payload={"gate_id": 1}))
    db.commit()
    db.add(ActionApproval(action="gate_pass", dedup_key="gate:1", payload={"gate_id": 1}))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    first = db.query(ActionApproval).one()
    first.status, first.decided_at, first.decided_by = "rejected", first.requested_at, "h"
    db.commit()
    db.add(ActionApproval(action="gate_pass", dedup_key="gate:1", payload={"gate_id": 1}))
    db.commit()


def test_approval_action_and_status_are_constrained(db):
    db.add(ActionApproval(action="deploy_erp", dedup_key="x", payload={}))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(ActionApproval(action="mail_send", dedup_key="y", payload={}, status="maybe"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_executed_approval_must_have_been_approved_first(db):
    db.add(ActionApproval(action="mail_send", dedup_key="z", payload={}, status="executed"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_migration_downgrades_and_upgrades_cleanly(engine):
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(cfg, "0016")
    try:
        assert RNBD_TABLES.isdisjoint(inspect(engine).get_table_names())
    finally:
        command.upgrade(cfg, "head")
    assert RNBD_TABLES <= set(inspect(engine).get_table_names())
