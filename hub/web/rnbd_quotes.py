"""R&BD AI 견적 검토 화면: 추출된 견적을 원본과 나란히 보고, 줄마다 맞음/틀림을 남긴다."""
import secrets
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hub.db.rnbd import Product
from hub.db.rnbd_quotes import Quote, QuoteAttachment, QuoteLine
from hub.db.session import get_db
from hub.services import rnbd_compare, rnbd_purchase, rnbd_review
from hub.web.actions import CSRF_KEY, csrf_token
from hub.web.auth import is_admin
from hub.web.routes import templates

router = APIRouter()
Db = Annotated[Session, Depends(get_db)]
_LISTED = ("extracted", "reviewed")
_INLINE = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_DOWNLOAD = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             ".xls": "application/vnd.ms-excel", ".csv": "text/csv"}


def _login(request: Request):
    return RedirectResponse("/login", status_code=303)


def _quote(db: Session, quote_id: int) -> Quote:
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(404, "quote not found")
    return quote


@router.get("/rnbd/quotes", response_class=HTMLResponse)
def quote_list(request: Request, db: Db):
    if not is_admin(request):
        return _login(request)
    counts = (select(QuoteLine.quote_id, func.count().label("lines"),
                     func.count().filter(QuoteLine.review.is_not(None)).label("checked"),
                     func.count().filter(QuoteLine.review == "wrong").label("wrong"))
              .group_by(QuoteLine.quote_id).subquery())
    rows = db.execute(select(Quote, counts.c.lines, counts.c.checked, counts.c.wrong)
                      .join(counts, counts.c.quote_id == Quote.id)
                      .where(Quote.status.in_(_LISTED)).order_by(Quote.received_at.desc())).all()
    return templates.TemplateResponse(request, "rnbd_quotes.html", {
        "rows": rows, "evaluation": rnbd_review.evaluation(db), "tz": request.app.state.settings.timezone})


@router.get("/rnbd/quotes/{quote_id}", response_class=HTMLResponse)
def quote_detail(quote_id: int, request: Request, db: Db):
    if not is_admin(request):
        return _login(request)
    quote = _quote(db, quote_id)
    attachments = list(db.scalars(select(QuoteAttachment).where(QuoteAttachment.quote_id == quote.id)
                                  .order_by(QuoteAttachment.id)))
    settings = request.app.state.settings
    lines = rnbd_review.quote_lines(db, quote.id)
    comparison = rnbd_compare.compare_quote(db, quote, price_tolerance=settings.rnbd_price_tolerance,
                                            lead_time_warn_days=settings.rnbd_lead_time_warn_days)
    return templates.TemplateResponse(request, "rnbd_quote.html", {
        "quote": quote, "lines": lines, "attachments": attachments, "comparison": comparison,
        "options": rnbd_compare.option_totals(lines), "money": rnbd_compare.money,
        "products": list(db.scalars(select(Product).order_by(Product.name))),
        "extraction": quote.extraction or {}, "csrf": csrf_token(request),
        "tz": request.app.state.settings.timezone})


@router.get("/rnbd/quotes/{quote_id}/purchase-request", response_class=HTMLResponse)
def quote_purchase_request(quote_id: int, request: Request, db: Db, option: str | None = None):
    if not is_admin(request):
        return _login(request)
    quote = _quote(db, quote_id)
    settings = request.app.state.settings
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    attachments = list(db.scalars(select(QuoteAttachment).where(QuoteAttachment.quote_id == quote.id)
                                  .order_by(QuoteAttachment.id)))
    return templates.TemplateResponse(request, "rnbd_purchase.html", {
        "quote": quote, "draft": rnbd_purchase.draft(quote, rnbd_review.quote_lines(db, quote.id), option=option,
                                                     today=today),
        "attachments": attachments, "money": rnbd_compare.money})


@router.get("/rnbd/quotes/{quote_id}/files/{attachment_id}")
def quote_file(quote_id: int, attachment_id: int, request: Request, db: Db):
    if not is_admin(request):
        return _login(request)
    att = db.get(QuoteAttachment, attachment_id)
    if att is None or att.quote_id != quote_id:
        raise HTTPException(404, "file not found")
    store = Path(request.app.state.settings.quote_store_dir).expanduser().resolve()
    path = Path(att.stored_path).resolve()
    if not path.is_relative_to(store) or not path.is_file():
        raise HTTPException(404, "file not found")
    ext = path.suffix.lower()
    media = _INLINE.get(ext) or _DOWNLOAD.get(ext) or "application/octet-stream"
    disposition = "inline" if ext in _INLINE else "attachment"
    # 거래처가 보낸 파일이다: 이 사이트의 권한으로 스크립트가 돌지 않게 sandbox 로 내보낸다
    headers = {"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}
    return FileResponse(path, media_type=media, filename=att.filename, content_disposition_type=disposition,
                        headers=headers)


@router.post("/rnbd/quotes/{quote_id}/review")
async def quote_review(quote_id: int, request: Request, db: Db, csrf: Annotated[str, Form(max_length=128)]):
    if not is_admin(request):
        raise HTTPException(401, "login required")
    expected = request.session.get(CSRF_KEY)
    if not expected or not secrets.compare_digest(expected, csrf or ""):
        raise HTTPException(403, "invalid form token")
    quote = _quote(db, quote_id)
    form = await request.form()
    decisions = {}
    for line in rnbd_review.quote_lines(db, quote.id):
        verdict = form.get(f"review_{line.id}")
        if isinstance(verdict, str) and verdict:
            note = form.get(f"note_{line.id}")
            decisions[line.id] = (verdict, note if isinstance(note, str) else "")
    rnbd_review.record_review(db, quote, decisions, datetime.now(timezone.utc))
    return RedirectResponse(f"/rnbd/quotes/{quote.id}", status_code=303)


@router.post("/rnbd/quotes/{quote_id}/product")
def quote_product(quote_id: int, request: Request, db: Db, csrf: Annotated[str, Form(max_length=128)],
                  product: Annotated[str, Form(max_length=63)] = ""):
    if not is_admin(request):
        raise HTTPException(401, "login required")
    expected = request.session.get(CSRF_KEY)
    if not expected or not secrets.compare_digest(expected, csrf or ""):
        raise HTTPException(403, "invalid form token")
    quote = _quote(db, quote_id)
    target = None
    if product:
        target = db.scalar(select(Product).where(Product.slug == product))
        if target is None:
            raise HTTPException(422, "그런 제품이 없습니다")
    quote.product_id = target.id if target else None
    db.commit()
    return RedirectResponse(f"/rnbd/quotes/{quote.id}", status_code=303)
