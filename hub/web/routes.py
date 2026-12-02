from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from hub.api.envelope import ok
from hub.db.models import Media
from hub.db.session import get_db
from hub.security import verify_password
from hub.services import task_detail
from hub.services.overview import badge_counts, build_overview, done_since
from hub.web import formatting
from hub.web.actions import csrf_token
from hub.web.viewmode import is_mobile, remember_choice
from hub.web.auth import SESSION_KEY, client_key, is_admin

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.globals.update(
    ago=formatting.ago, by_priority=formatting.by_priority, is_mobile=is_mobile, local_time=formatting.local_time, pct_level=formatting.pct_level,
    text_lines=formatting.text_lines,
    duration=formatting.duration, period_text=formatting.period_text, d_day=formatting.d_day, local_date=formatting.local_date,
    is_admin=is_admin, KIND=formatting.KIND_LABELS, AGENT=formatting.AGENT_LABELS, BOARD=formatting.BOARD_LABELS,
    STATUS=formatting.STATUS_LABELS, STEP=task_detail.STEP_LABELS, NODE=formatting.NODE_LABELS, STEP_STATUS=formatting.STEP_STATUS, LOGIN=formatting.LOGIN_LABELS,
)
Db = Annotated[Session, Depends(get_db)]


def _overview_context(request: Request, db: Session) -> dict:
    settings = request.app.state.settings
    now = datetime.now(timezone.utc)
    return {"view": build_overview(db, now, settings.offline_after_seconds), "now": now, "tz": settings.timezone,
            "done_today": done_since(db, now - timedelta(hours=24))}


@router.get("/healthz")
def healthz(db: Db) -> dict:
    db.execute(text("SELECT 1"))
    return ok({"db": "ok"})


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login")
def login(request: Request, password: Annotated[str, Form(max_length=256)]):
    limiter, key = request.app.state.login_limiter, client_key(request)
    if limiter.blocked(key):
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "시도가 너무 많습니다. 5분 뒤 다시 시도하세요."}, status_code=429)
    if not verify_password(password, request.app.state.settings.admin_password_hash):
        limiter.record_failure(key)
        return templates.TemplateResponse(request, "login.html", {"error": "비밀번호가 틀렸습니다."},
                                          status_code=401)
    limiter.reset(key)
    request.session.clear()
    request.session[SESSION_KEY] = True
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/", response_class=HTMLResponse)
def overview(request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    remember_choice(request)
    if is_mobile(request):
        return RedirectResponse("/m", status_code=303)
    return templates.TemplateResponse(request, "overview.html", _overview_context(request, db))


@router.get("/partials/badges")
def badges(request: Request, db: Db) -> dict:
    if not is_admin(request):
        raise HTTPException(401, "login required")
    return ok(badge_counts(db))


@router.get("/partials/overview", response_class=HTMLResponse)
def overview_partial(request: Request, db: Db):
    if not is_admin(request):
        raise HTTPException(401, "login required")
    return templates.TemplateResponse(request, "_overview.html", _overview_context(request, db))


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_page(task_id: int, request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    detail = task_detail.load(db, task_id)
    if detail is None:
        raise HTTPException(404, "task not found")
    settings = request.app.state.settings
    return templates.TemplateResponse(request, "task.html", {"d": detail, "now": datetime.now(timezone.utc),
                                                             "tz": settings.timezone, "csrf": csrf_token(request)})


@router.get("/media/{media_id}")
def media(media_id: int, request: Request, db: Db):
    if not is_admin(request):
        raise HTTPException(401, "login required")
    item = db.get(Media, media_id)
    if item is None:
        raise HTTPException(404, "not found")
    return Response(item.data, media_type=item.content_type,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})
