"""R&BD AI 견적 작업공간: cto@ 메일함의 「견적」 라벨 메일 한 통이 견적 한 건이다.

첨부는 원본 그대로(sha256) 보관하고, 추출한 라인에는 원문 위치(source_ref)를 붙여
사람이 금액을 원본과 맞춰 볼 수 있게 한다.
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, Text,
                        UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

import hub.db.rnbd  # noqa: F401  products·work_bom_lines 를 가리키는 외래 키가 있어 함께 불러온다
from hub.db.models import Base, _in

QUOTE_STATUSES = ("received", "extracted", "failed", "reviewed", "duplicate", "no_quote")
LINE_KINDS = ("item", "discount", "fee")
LINE_REVIEWS = ("ok", "wrong")


class Quote(Base):
    __tablename__ = "quotes"
    __table_args__ = (CheckConstraint(_in("status", QUOTE_STATUSES), name="quote_status_valid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    gmail_message_id: Mapped[str] = mapped_column(String(64), unique=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(64))
    from_addr: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body_text: Mapped[str | None] = mapped_column(Text)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    supplier_name: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10), default="received", server_default="received")
    extraction: Mapped[dict | None] = mapped_column(JSONB)
    extracted_by: Mapped[str | None] = mapped_column(String(64))
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    extract_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuoteAttachment(Base):
    __tablename__ = "quote_attachments"
    __table_args__ = (
        CheckConstraint("size_bytes >= 0", name="quote_attachment_size_valid"),
        UniqueConstraint("quote_id", "sha256", name="one_attachment_per_content"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(128))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    stored_path: Mapped[str] = mapped_column(Text)


class QuoteLine(Base):
    __tablename__ = "quote_lines"
    __table_args__ = (
        CheckConstraint(_in("kind", LINE_KINDS), name="quote_line_kind_valid"),
        CheckConstraint("review IS NULL OR " + _in("review", LINE_REVIEWS), name="quote_line_review_valid"),
        # 할인 줄만 음수가 될 수 있다
        CheckConstraint("unit_price IS NULL OR unit_price >= 0 OR kind = 'discount'", name="quote_line_price_valid"),
        CheckConstraint("amount IS NULL OR amount >= 0 OR kind = 'discount'", name="quote_line_amount_valid"),
        CheckConstraint("qty IS NULL OR qty > 0", name="quote_line_qty_valid"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="quote_line_currency_valid"),
        CheckConstraint("length(source_ref) > 0", name="quote_line_has_source"),
        UniqueConstraint("quote_id", "line_no", name="one_quote_line_per_no"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id", ondelete="CASCADE"))
    line_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10), default="item", server_default="item")
    item_name: Mapped[str] = mapped_column(String(300))
    spec: Mapped[str | None] = mapped_column(Text)
    qty: Mapped[Decimal | None] = mapped_column(Numeric(14, 3))
    unit: Mapped[str | None] = mapped_column(String(16))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    vat_included: Mapped[bool | None] = mapped_column(Boolean)
    moq: Mapped[Decimal | None] = mapped_column(Numeric(14, 3))
    lead_time_days: Mapped[int | None] = mapped_column(Integer)
    option_label: Mapped[str | None] = mapped_column(String(100))
    # 원문 위치: "견적서.pdf p1 표1 3행" 처럼 사람이 원본에서 찾을 수 있게
    source_ref: Mapped[str] = mapped_column(Text)
    bom_line_id: Mapped[int | None] = mapped_column(ForeignKey("work_bom_lines.id", ondelete="SET NULL"))
    # 사람이 원본과 대조한 결과. C-2 평가셋(금액 필드 오류 0건)의 근거가 된다
    review: Mapped[str | None] = mapped_column(String(5))
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
