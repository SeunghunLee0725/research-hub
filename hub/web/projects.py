import re
import secrets
from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hub.api.envelope import ok
from hub.db.models import PROJECT_KINDS, Node, Project, Task, Upload
from hub.db.session import get_db
from hub.services import director, projects, tasks, uploads
from hub.web.director import milestones_text
from hub.web.actions import CSRF_KEY, csrf_token
from hub.web.auth import is_admin
from hub.web.routes import templates

router = APIRouter()
Db = Annotated[Session, Depends(get_db)]
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_FILES_PER_REQUEST = 20
Text = lambda n: Annotated[str, Form(max_length=n)]  # noqa: E731


def _admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(401, "login required")


def _check_csrf(request: Request, token: str) -> None:
    expected = request.session.get(CSRF_KEY)
    if not expected or not secrets.compare_digest(expected, token or ""):
        raise HTTPException(403, "invalid form token")


def _project(db: Session, slug: str) -> Project:
    project = db.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        raise HTTPException(404, "project not found")
    return project


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kind_and_period(kind: str, starts_on: str, ends_on: str) -> tuple[str, date | None, date | None]:
    kind = kind.strip() or "research"
    if kind not in PROJECT_KINDS:
        raise HTTPException(422, "프로젝트 종류는 연구과제 또는 단기 프로젝트입니다")
    try:
        start = date.fromisoformat(starts_on) if starts_on.strip() else None
        end = date.fromisoformat(ends_on) if ends_on.strip() else None
    except ValueError as exc:
        raise HTTPException(422, "날짜는 YYYY-MM-DD 형식이어야 합니다") from exc
    if start and end and start > end:
        raise HTTPException(422, "시작일이 종료일보다 늦습니다")
    return kind, start, end


@router.get("/projects/new", response_class=HTMLResponse)
def new_project(request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    nodes = db.scalars(select(Node).where(Node.disabled.is_(False)).order_by(Node.name)).all()
    return templates.TemplateResponse(request, "project_new.html", {"nodes": nodes, "csrf": csrf_token(request)})


@router.post("/projects")
def create_project(request: Request, db: Db, csrf: Text(128), slug: Text(63), name: Text(200), node: Text(64),
                   workdir: Text(300) = "", context: Text(20000) = "", plan: Text(200000) = "",
                   kind: Text(16) = "", starts_on: Text(10) = "", ends_on: Text(10) = "", director: Text(1) = ""):
    _admin(request)
    _check_csrf(request, csrf)
    kind, start, end = _kind_and_period(kind, starts_on, ends_on)
    slug = slug.strip()
    if not SLUG_RE.fullmatch(slug):
        raise HTTPException(422, "프로젝트 ID는 영문 소문자·숫자·하이픈만 쓸 수 있습니다")
    if db.scalar(select(Node).where(Node.name == node, Node.disabled.is_(False))) is None:
        raise HTTPException(422, "머신을 선택하세요")
    workdir = workdir.strip() or f"~/research_projects/{slug}"
    if not (workdir.startswith("/") or workdir.startswith("~/")) or ".." in workdir.split("/"):
        raise HTTPException(422, "작업 폴더는 / 또는 ~/ 로 시작하는 경로여야 합니다")
    project = Project(slug=slug, name=name.strip() or slug, workdir=workdir, node_selector=[f"node:{node}"],
                      context=context.strip() or None, kind=kind, starts_on=start, ends_on=end,
                      director_enabled=director == "1")
    db.add(project)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "같은 ID의 프로젝트가 이미 있습니다") from exc
    if plan.strip():
        uploads.add_upload(db, project, "plan.md", plan.encode())
    return RedirectResponse(f"/projects/{slug}", status_code=303)


@router.get("/projects/{slug}", response_class=HTMLResponse)
def project_page(slug: str, request: Request, db: Db):
    if not is_admin(request):
        return RedirectResponse("/login", status_code=303)
    project = _project(db, slug)
    task_rows = db.scalars(select(Task).where(Task.project_id == project.id).order_by(Task.id.desc())).all()
    files = db.scalars(select(Upload).where(Upload.project_id == project.id).order_by(Upload.id.desc())).all()
    active = next((t for t in task_rows if t.status not in ("done", "cancelled")), None)
    last = task_rows[0] if task_rows and active is None else None
    return templates.TemplateResponse(request, "project.html", {
        "p": project, "tasks": task_rows, "files": files, "active": active, "last": last,
        "csrf": csrf_token(request), "dir": _director_context(db, project),
        "node": project.node_selector[0].removeprefix("node:") if project.node_selector else "-",
        "now": _now(), "tz": request.app.state.settings.timezone})


def _director_context(db: Session, project: Project) -> dict:
    pending = director.pending_for_project(db, project)
    return {"pending": pending, "candidates": {row.id: director.candidates(db, row) for row in pending},
            "recent": director.decisions(db, project, 15),
            "usage": director.budget_usage(db, project, _now()), "stall": director.stall_count(db, project),
            "milestones_text": milestones_text(project.charter)}


@router.post("/projects/{slug}/uploads")
async def upload_files(slug: str, request: Request, db: Db, files: list[UploadFile]):
    _admin(request)
    _check_csrf(request, request.headers.get("X-CSRF-Token", ""))
    project = _project(db, slug)
    if project.closed_at is not None:
        raise HTTPException(409, "종료된 프로젝트에는 자료를 올릴 수 없습니다")
    if len(files) > MAX_FILES_PER_REQUEST:
        raise HTTPException(413, f"한 번에 {MAX_FILES_PER_REQUEST}개까지 올릴 수 있습니다")
    saved = []
    for item in files:
        data = await item.read(uploads.MAX_BYTES + 1)
        try:
            upload = uploads.add_upload(db, project, item.filename or "", data)
        except ValueError as exc:
            raise HTTPException(413 if len(data) > uploads.MAX_BYTES else 422, str(exc)) from exc
        saved.append({"id": upload.id, "path": upload.path, "size": upload.size})
    return ok(saved)


@router.post("/projects/{slug}/tasks")
def add_task(slug: str, request: Request, db: Db, csrf: Text(128), title: Text(200), objective: Text(8000),
             criteria: Text(4000) = "", start: Text(4) = ""):
    _admin(request)
    _check_csrf(request, csrf)
    project = _project(db, slug)
    try:
        task = tasks.create_task(db, project, title.strip(), objective.strip(), criteria.strip() or None)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "이 프로젝트에는 진행 중인 작업이 있습니다(프로젝트당 1개)") from exc
    if start:
        tasks.approve_start(db, task, _now())
    return RedirectResponse(f"/tasks/{task.id}", status_code=303)


@router.post("/projects/{slug}/resume")
def resume_project(slug: str, request: Request, db: Db, csrf: Text(128)):
    """Propose the previous task again, carrying its objective, criteria and how it stopped."""
    _admin(request)
    _check_csrf(request, csrf)
    project = _project(db, slug)
    try:
        task = tasks.resume_from(db, project, _now())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/tasks/{task.id}", status_code=303)


@router.post("/projects/{slug}/settings")
def update_settings(slug: str, request: Request, db: Db, csrf: Text(128), name: Text(200), context: Text(20000) = "",
                    kind: Text(16) = "", starts_on: Text(10) = "", ends_on: Text(10) = ""):
    _admin(request)
    _check_csrf(request, csrf)
    project = _project(db, slug)
    kind, start, end = _kind_and_period(kind or project.kind, starts_on, ends_on)
    project.name, project.context = name.strip() or project.name, context.strip() or None
    project.kind, project.starts_on, project.ends_on = kind, start, end
    db.commit()
    return RedirectResponse(f"/projects/{slug}", status_code=303)


@router.post("/projects/{slug}/close")
def close_project(slug: str, request: Request, db: Db, csrf: Text(128), confirm: Text(4) = "", note: Text(4000) = ""):
    """End a finished project. Its tasks, results and uploads stay in the hub; its workdir stays on the node."""
    _admin(request)
    _check_csrf(request, csrf)
    if confirm != "1":
        raise HTTPException(422, "종료 확인에 체크하세요")
    try:
        projects.close_project(db, _project(db, slug), _now(), note.strip() or None)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/projects/{slug}", status_code=303)


@router.post("/projects/{slug}/reopen")
def reopen_project(slug: str, request: Request, db: Db, csrf: Text(128)):
    _admin(request)
    _check_csrf(request, csrf)
    try:
        projects.reopen_project(db, _project(db, slug))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse(f"/projects/{slug}", status_code=303)
