"""Board API: lets an outside orchestrator (Paperclip's research PI agent) read projects and propose tasks.

Proposed tasks enter the hub's normal flow (start approval, director, operator); nothing here starts work.
"""
import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hub.api.envelope import ok
from hub.db.models import TASK_FINISHED, Event, Project, Task
from hub.db.session import get_db
from hub.security import hash_token
from hub.services import tasks

router = APIRouter(prefix="/board/v1")
Db = Annotated[Session, Depends(get_db)]
RECENT_TASKS = 10
RECENT_EVENTS = 30


def require_board(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    expected = request.app.state.settings.board_token_hash
    if not expected:
        raise HTTPException(404)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme != "Bearer" or not token or not hmac.compare_digest(hash_token(token), expected):
        raise HTTPException(401, "invalid board token")


router.dependencies.append(Depends(require_board))


class NewTask(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    objective: str = Field(min_length=1, max_length=8000)
    success_criteria: str | None = Field(default=None, max_length=4000)


def _task_summary(task: Task) -> dict:
    return {"id": task.id, "title": task.title, "status": task.status,
            "updated_at": task.updated_at.isoformat() if task.updated_at else None,
            "result_card": task.result_card}


def _open_task(db: Session, project: Project) -> Task | None:
    return db.scalar(select(Task).where(Task.project_id == project.id, Task.status.notin_(TASK_FINISHED)))


def _project(db: Session, slug: str) -> Project:
    project = db.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        raise HTTPException(404, "project not found")
    return project


def _project_summary(db: Session, project: Project) -> dict:
    open_task = _open_task(db, project)
    return {"slug": project.slug, "name": project.name, "kind": project.kind,
            "closed": project.closed_at is not None, "director_enabled": project.director_enabled,
            "open_task": _task_summary(open_task) if open_task else None}


@router.get("/projects")
def list_projects(db: Db):
    projects = db.scalars(select(Project).order_by(Project.id)).all()
    return ok([_project_summary(db, p) for p in projects])


@router.get("/projects/{slug}")
def project_detail(slug: str, db: Db):
    project = _project(db, slug)
    recent = db.scalars(select(Task).where(Task.project_id == project.id)
                        .order_by(Task.id.desc()).limit(RECENT_TASKS)).all()
    return ok({**_project_summary(db, project), "charter": project.charter,
               "recent_tasks": [_task_summary(t) for t in recent]})


@router.get("/tasks/{task_id}")
def task_detail(task_id: int, db: Db):
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "task not found")
    events = db.scalars(select(Event).where(Event.task_id == task.id)
                        .order_by(Event.at.desc(), Event.id.desc()).limit(RECENT_EVENTS)).all()
    project = db.get(Project, task.project_id)
    return ok({**_task_summary(task), "project": project.slug, "objective": task.objective,
               "success_criteria": task.success_criteria,
               "events": [{"at": e.at.isoformat(), "level": e.level, "message": e.message} for e in events]})


@router.post("/projects/{slug}/tasks", status_code=201)
def propose_task(slug: str, body: NewTask, db: Db):
    project = _project(db, slug)
    try:
        task = tasks.create_task(db, project, body.title.strip(), body.objective.strip(),
                                 (body.success_criteria or "").strip() or None)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "이 프로젝트에는 진행 중인 작업이 있습니다(프로젝트당 1개)") from exc
    return ok(_task_summary(task))
