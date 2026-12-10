"""R&BD AI: 제품 개발 작업공간의 테이블.

제품 하나에 트랙(설계·펌웨어·소프트웨어·테스트)별 Hub 프로젝트가 붙고, 게이트 G1~G5 를 지난다.
ERP 는 읽기만 하며, 판단에 쓴 응답은 erp_snapshots 에 그때 모습 그대로 남긴다.
게이트 통과·메일 발송·외부 공유는 action_approvals 에서 사람이 승인한 뒤에만 실행한다.
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text,
                        UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hub.db.models import Base, _in

PRODUCT_STATUSES = ("active", "paused", "closed")
PRD_STATUSES = ("requested", "drafted", "failed")
TRACKS = ("design", "fw", "sw", "test")
GATE_CODES = ("G1", "G2", "G3", "G4", "G5")
GATE_STATUSES = ("open", "passed")
REQUIREMENT_PRIORITIES = ("must", "should", "could")
REQUIREMENT_STATUSES = ("draft", "agreed", "dropped")
APPROVAL_ACTIONS = ("gate_pass", "mail_send", "external_share")
APPROVAL_STATUSES = ("pending", "approved", "rejected", "expired", "executed")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint(_in("status", PRODUCT_STATUSES), name="product_status_valid"),
                      CheckConstraint(f"prd_status IS NULL OR {_in('prd_status', PRD_STATUSES)}",
                                      name="product_prd_status_valid"))
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(8), default="active", server_default="active")
    # ERP research.project 의 id. 예산 대조의 기준이 된다.
    erp_project_id: Mapped[int | None] = mapped_column(BigInteger)
    # 제품 요구사항 문서. director 제품 모드가 자료(prd_sources: 파일 이름 → 본문)로 초안을 쓰고 사람이 고친다
    prd: Mapped[str | None] = mapped_column(Text)
    prd_status: Mapped[str | None] = mapped_column(String(10))
    prd_error: Mapped[str | None] = mapped_column(Text)
    prd_sources: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProductTrack(Base):
    """제품 ↔ 트랙별 Hub 프로젝트. Hub 는 프로젝트당 진행 작업이 하나라 트랙마다 프로젝트를 둔다."""
    __tablename__ = "product_tracks"
    __table_args__ = (
        CheckConstraint(_in("track", TRACKS), name="product_track_valid"),
        UniqueConstraint("product_id", "track", name="one_project_per_track"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    track: Mapped[str] = mapped_column(String(8))
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), unique=True)


class Gate(Base):
    __tablename__ = "gates"
    __table_args__ = (
        CheckConstraint(_in("code", GATE_CODES), name="gate_code_valid"),
        CheckConstraint(_in("status", GATE_STATUSES), name="gate_status_valid"),
        CheckConstraint("status <> 'passed' OR passed_at IS NOT NULL", name="gate_passed_has_time"),
        # 게이트는 사람의 승인으로만 통과한다. 승인 기록은 지울 수 없다(RESTRICT).
        CheckConstraint("status <> 'passed' OR approval_id IS NOT NULL", name="gate_passed_has_approval"),
        UniqueConstraint("product_id", "code", name="one_gate_per_code"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(String(2))
    status: Mapped[str] = mapped_column(String(8), default="open", server_default="open")
    criteria: Mapped[str | None] = mapped_column(Text)
    passed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approval_id: Mapped[int | None] = mapped_column(ForeignKey("action_approvals.id", ondelete="RESTRICT"),
                                                    unique=True)


class Requirement(Base):
    __tablename__ = "requirements"
    __table_args__ = (
        CheckConstraint(_in("priority", REQUIREMENT_PRIORITIES), name="requirement_priority_valid"),
        CheckConstraint(_in("status", REQUIREMENT_STATUSES), name="requirement_status_valid"),
        UniqueConstraint("product_id", "code", name="one_requirement_per_code"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str | None] = mapped_column(Text)
    # 테스트 합격 기준. G1 에서 정한다.
    acceptance: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(8), default="must", server_default="must")
    status: Mapped[str] = mapped_column(String(8), default="draft", server_default="draft")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkBomLine(Base):
    """작업용 BOM. ERP 품목 마스터와 별개로, 설계 중에 바뀌는 부품 목록이다."""
    __tablename__ = "work_bom_lines"
    __table_args__ = (
        CheckConstraint("qty > 0", name="bom_qty_positive"),
        UniqueConstraint("product_id", "line_no", name="one_bom_line_per_no"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    line_no: Mapped[int] = mapped_column(Integer)
    part_name: Mapped[str] = mapped_column(String(200))
    spec: Mapped[str | None] = mapped_column(Text)
    qty: Mapped[Decimal] = mapped_column(Numeric(14, 3))
    unit: Mapped[str] = mapped_column(String(16))
    erp_item_code: Mapped[str | None] = mapped_column(String(64))
    supplier_hint: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)


class ErpSnapshot(Base):
    """판단에 쓴 ERP 응답. 나중에 다시 봐도 같은 근거가 보여야 하므로 원문을 그대로 둔다."""
    __tablename__ = "erp_snapshots"
    __table_args__ = (Index("erp_snapshots_product_at", "product_id", "fetched_at"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    # 제품이 지워져도 근거 기록은 남긴다.
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    endpoint: Mapped[str] = mapped_column(String(200))
    params: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'"))
    response: Mapped[dict | list] = mapped_column(JSONB)
    response_sha256: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(200))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActionApproval(Base):
    """사람의 승인이 있어야 실행되는 일(L3). 실행은 approved 를 거쳐 executed 로만 간다."""
    __tablename__ = "action_approvals"
    __table_args__ = (
        CheckConstraint(_in("action", APPROVAL_ACTIONS), name="action_approval_action_valid"),
        CheckConstraint(_in("status", APPROVAL_STATUSES), name="action_approval_status_valid"),
        CheckConstraint("status <> 'executed' OR (decided_at IS NOT NULL AND executed_at IS NOT NULL)",
                        name="action_approval_executed_after_decision"),
        CheckConstraint("status NOT IN ('approved', 'rejected') OR (decided_at IS NOT NULL AND decided_by IS NOT NULL)",
                        name="action_approval_decision_recorded"),
        Index("one_pending_action_approval", "dedup_key", unique=True, postgresql_where=text("status = 'pending'")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(16))
    dedup_key: Mapped[str] = mapped_column(String(200))
    payload: Mapped[dict] = mapped_column(JSONB)
    summary: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(8), default="pending", server_default="pending")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
