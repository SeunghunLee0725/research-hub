"""Board API: a token-authenticated JSON view of projects and tasks for an outside orchestrator (Paperclip)."""
import pytest
from fastapi.testclient import TestClient

from hub.config import Settings
from hub.db.models import Approval, Task
from hub.main import create_app
from hub.security import hash_token
from hub.services.projects import create_project, close_project
from tests.conftest import NOW

BOARD_TOKEN = "board-token-for-tests-0123456789abcdef"


@pytest.fixture()
def board_settings(settings):
    return Settings(**{**settings.model_dump(), "board_token_hash": hash_token(BOARD_TOKEN)})


@pytest.fixture()
def board(board_settings, db):
    with TestClient(create_app(board_settings)) as c:
        c.headers.update({"Authorization": f"Bearer {BOARD_TOKEN}"})
        yield c


@pytest.fixture()
def project(db):
    return create_project(db, "plasma-kg", "Plasma KG", "/home/shlee/research_projects/plasma-kg", ["gpu"])


def test_rejects_missing_or_wrong_token(board, project):
    assert board.get("/board/v1/projects", headers={"Authorization": ""}).status_code == 401
    assert board.get("/board/v1/projects", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_disabled_when_no_token_configured(settings, db):
    with TestClient(create_app(settings)) as c:
        resp = c.get("/board/v1/projects", headers={"Authorization": f"Bearer {BOARD_TOKEN}"})
    assert resp.status_code == 404


def test_lists_projects_with_open_task(board, db, project):
    db.add(Task(project_id=project.id, title="t1", objective="o", status="running"))
    db.commit()
    body = board.get("/board/v1/projects").json()
    assert body["success"] is True
    [p] = body["data"]
    assert p["slug"] == "plasma-kg"
    assert p["closed"] is False
    assert p["open_task"]["title"] == "t1"
    assert p["open_task"]["status"] == "running"


def test_project_detail_lists_recent_tasks(board, db, project):
    db.add_all([Task(project_id=project.id, title=f"t{i}", objective="o", status="done",
                     result_card={"conclusion": f"c{i}"}) for i in range(3)])
    db.commit()
    data = board.get("/board/v1/projects/plasma-kg").json()["data"]
    assert data["slug"] == "plasma-kg"
    assert [t["title"] for t in data["recent_tasks"]] == ["t2", "t1", "t0"]
    assert data["recent_tasks"][0]["result_card"] == {"conclusion": "c2"}


def test_unknown_project_is_404(board):
    assert board.get("/board/v1/projects/nope").status_code == 404


def test_task_detail_includes_events(board, db, project):
    created = board.post("/board/v1/projects/plasma-kg/tasks",
                         json={"title": "새 분석", "objective": "목표", "success_criteria": "기준"}).json()["data"]
    data = board.get(f"/board/v1/tasks/{created['id']}").json()["data"]
    assert data["title"] == "새 분석"
    assert data["project"] == "plasma-kg"
    assert data["events"][0]["message"].startswith("작업 제안됨")


def test_create_task_is_proposed_and_waits_for_start_approval(board, db, project):
    resp = board.post("/board/v1/projects/plasma-kg/tasks",
                      json={"title": "새 분석", "objective": "목표", "success_criteria": "기준"})
    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["status"] == "proposed"
    task = db.get(Task, data["id"])
    assert task.success_criteria == "기준"
    approval = db.query(Approval).filter_by(task_id=task.id).one()
    assert (approval.kind, approval.status) == ("start", "pending")


def test_create_task_validates_input(board, project):
    assert board.post("/board/v1/projects/plasma-kg/tasks", json={"title": "", "objective": "o"}).status_code == 422
    assert board.post("/board/v1/projects/plasma-kg/tasks", json={"title": "t"}).status_code == 422


def test_create_task_conflicts_when_project_busy_or_closed(board, db, project):
    first = board.post("/board/v1/projects/plasma-kg/tasks", json={"title": "a", "objective": "o"})
    assert first.status_code == 201
    second = board.post("/board/v1/projects/plasma-kg/tasks", json={"title": "b", "objective": "o"})
    assert second.status_code == 409
    db.get(Task, first.json()["data"]["id"]).status = "cancelled"
    db.commit()
    close_project(db, project, NOW, "끝")
    closed = board.post("/board/v1/projects/plasma-kg/tasks", json={"title": "c", "objective": "o"})
    assert closed.status_code == 409
