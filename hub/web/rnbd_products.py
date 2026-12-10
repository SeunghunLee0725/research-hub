"""R&BD AI 제품 화면(D-1): 게이트·트랙 작업·견적·ERP 스냅샷을 한 화면에 모은다."""
import secrets
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hub.db.models import Project
from hub.db.rnbd import Product
from hub.db.rnbd_quotes import QuoteLine
from hub.db.session import get_db
from hub.services import rnbd_bom, rnbd_products
from hub.services.erp_client import ErpError, erp_client_from
from hub.services.rnbd_compare import money
from hub.web.actions import CSRF_KEY, csrf_token
from hub.web.auth import is_admin
from hub.web.routes import templates

router = APIRouter()
Db = Annotated[Session, Depends(get_db)]
Text = lambda n: Annotated[str, Form(max_length=n)]  # noqa: E731


def _admin(request: Request, csrf: str) -> None:
    if not is_admin(request):
        raise HTTPException(401, "login required")
    expected = request.session.get(CSRF_KEY)
    if not expected or not secrets.compare_digest(expected, csrf or ""):
        raise HTTPException(403, "invalid form token")


def _product(db: Session, slug: str) -> Product:
    product = db.scalar(select(Product).where(Product.slug == slug))
    if product is None:
        raise HTTPException(404, "product not found")
    return product


def _back(request: Request, product: Product, msg: str | None = None) -> RedirectResponse:
    if msg:
        request.session["rnbd_msg"] = msg[:300]
    return RedirectResponse(f"/rnbd/products/{product.slug}", status_code=303)


@router.get("/rnbd/products", response_class=HTMLResponse)
def product_list(request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    products = list(db.scalars(select(Product).order_by(Product.created_at.desc())))
    return templates.TemplateResponse(request, "rnbd_products.html", {
        "rows": [(p, rnbd_products.next_gate(db, p)) for p in products], "csrf": csrf_token(request)})


@router.post("/rnbd/products")
def product_create(request: Request, db: Db, csrf: Text(128), slug: Text(63), name: Text(200), summary: Text(2000) = "",
                   erp_project_id: Text(18) = ""):
    _admin(request, csrf)
    erp_id = erp_project_id.strip()
    if erp_id and not erp_id.isdigit():
        raise HTTPException(422, "ERP 과제 번호는 숫자여야 합니다")
    try:
        product = rnbd_products.create_product(db, slug=slug.strip(), name=name, summary=summary,
                                               erp_project_id=int(erp_id) if erp_id else None)
    except rnbd_products.ProductError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _back(request, product)


@router.get("/rnbd/products/{slug}", response_class=HTMLResponse)
def product_detail(slug: str, request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    view = rnbd_products.overview(db, _product(db, slug))
    ids = [q.id for q in view.quotes]
    totals = dict(db.execute(select(QuoteLine.quote_id, func.sum(QuoteLine.amount))
                             .where(QuoteLine.quote_id.in_(ids)).group_by(QuoteLine.quote_id)).all()) if ids else {}
    linked = {t.project.id for t in view.tracks}
    projects = [p for p in db.scalars(select(Project).order_by(Project.slug)) if p.id not in linked]
    return templates.TemplateResponse(request, "rnbd_product.html", {
        "v": view, "next_gate": rnbd_products.next_gate(db, view.product), "totals": totals, "money": money,
        "projects": projects, "track_labels": rnbd_products.TRACK_LABELS, "msg": request.session.pop("rnbd_msg", None),
        "csrf": csrf_token(request), "tz": request.app.state.settings.timezone})


@router.post("/rnbd/products/{slug}/gates/request")
def gate_request(slug: str, request: Request, db: Db, csrf: Text(128)):
    _admin(request, csrf)
    product = _product(db, slug)
    try:
        rnbd_products.request_next_gate(db, product, datetime.now(timezone.utc))
    except rnbd_products.ProductError as exc:
        return _back(request, product, str(exc))
    return _back(request, product, "텔레그램으로 승인 요청을 보냈습니다")


@router.post("/rnbd/products/{slug}/tracks")
def track_link(slug: str, request: Request, db: Db, csrf: Text(128), track: Text(8), project: Text(63)):
    _admin(request, csrf)
    product = _product(db, slug)
    try:
        rnbd_products.link_track(db, product, track, project)
    except rnbd_products.ProductError as exc:
        return _back(request, product, str(exc))
    return _back(request, product)


@router.post("/rnbd/products/{slug}/erp-refresh")
def erp_refresh(slug: str, request: Request, db: Db, csrf: Text(128)):
    _admin(request, csrf)
    product = _product(db, slug)
    client = erp_client_from(request.app.state.settings)
    if product.erp_project_id is None or client is None:
        return _back(request, product, "ERP 과제 번호나 ERP 연결 설정이 없습니다")
    try:
        client.snapshot(db, f"/v1/research/projects/{product.erp_project_id}", purpose="제품 화면 새로고침",
                        product_id=product.id)
    except ErpError as exc:
        db.rollback()
        return _back(request, product, f"ERP 조회 실패: {exc}")
    return _back(request, product)


@router.get("/rnbd/products/{slug}/erp-input", response_class=HTMLResponse)
def erp_input(slug: str, request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    product = _product(db, slug)
    return templates.TemplateResponse(request, "rnbd_erp_input.html", {
        "product": product, "sheet": rnbd_bom.erp_sheet(db, product), "money": money})


@router.post("/rnbd/products/{slug}/requirements")
def requirement_save(slug: str, request: Request, db: Db, csrf: Text(128), code: Text(16), title: Text(200),
                     priority: Text(8), status: Text(8), detail: Text(4000) = "", acceptance: Text(2000) = ""):
    _admin(request, csrf)
    product = _product(db, slug)
    try:
        rnbd_products.save_requirement(db, product, code=code, title=title, detail=detail, acceptance=acceptance,
                                       priority=priority, status=status)
    except rnbd_products.ProductError as exc:
        return _back(request, product, str(exc))
    return _back(request, product)


@router.post("/rnbd/products/{slug}/sources")
async def source_upload(slug: str, request: Request, db: Db, csrf: Annotated[str, Form(max_length=128)],
                        file: UploadFile):
    _admin(request, csrf)
    product = _product(db, slug)
    raw = await file.read(rnbd_products.MAX_SOURCE_CHARS * 4 + 1)
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "UTF-8 텍스트(.md, .txt) 자료만 넣을 수 있습니다") from exc
    if "\x00" in body:
        raise HTTPException(422, "UTF-8 텍스트(.md, .txt) 자료만 넣을 수 있습니다")
    name = (file.filename or "source.md").rsplit("/", 1)[-1][:120]
    try:
        rnbd_products.add_source(db, product, name, body)
    except rnbd_products.ProductError as exc:
        return _back(request, product, str(exc))
    return _back(request, product)


@router.post("/rnbd/products/{slug}/prd")
def prd_request(slug: str, request: Request, db: Db, csrf: Text(128)):
    _admin(request, csrf)
    product = _product(db, slug)
    rnbd_products.request_prd(db, product)
    return _back(request, product, "PRD 초안을 요청했습니다. 5분 안에 Claude 가 자료를 읽고 씁니다")
