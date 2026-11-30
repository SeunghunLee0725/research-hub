"""2026-11-30 사용자 지시: "작업 하나 끝날 때마다 묻지 말고 20개 정도 자동으로 돌린 뒤 물어봐라".
디렉터는 헌장 초안을 스스로 확정하고, 확정(또는 직전 점검)부터 작업 20개가 지나면 그때 한 번 묻는다."""
from datetime import timedelta

from hub.db.models import DirectorDecision, Task
from hub.services import director, leasing, scheduler
from tests.conftest import NOW
from tests.test_director import CHARTER, _direct, _finish_gate_step, _pending, _through_report, world  # noqa: F401


def test_the_director_confirms_its_own_charter_and_carries_on(db, world):  # noqa: F811
    node, project, task = world
    _through_report(db, node)
    small = {**CHARTER, "budget": {"max_tasks": 5, "max_run_hours": None, "deadline": None}}
    _finish_gate_step(db, node, "charter", {"charter": small, "summary": "기준선은 끝났다"})
    scheduler.tick(db, NOW)

    db.refresh(project)
    assert project.charter_confirmed_at is not None
    assert project.charter["budget"]["max_tasks"] == director.CHECKIN_TASKS  # 점검 전에 예산이 먼저 막지 않게
    row = db.query(DirectorDecision).filter(DirectorDecision.task_id == task.id).one()
    assert row.action == "charter" and row.status == "applied"
    assert director.pending_decision(db, task) is None
    assert leasing.lease_step(db, node, NOW).kind == "direct"


def _add_tasks(db, project, n):
    db.add_all([Task(project_id=project.id, title=f"과거 작업 {i}", objective="o", status="done") for i in range(n)])
    db.commit()


def test_after_twenty_tasks_the_director_stops_once_to_check_in(db, world):  # noqa: F811
    node, project, task = world
    director.confirm_charter(db, project, {**CHARTER, "budget": {"max_tasks": 100}}, NOW - timedelta(days=1))
    project.charter_confirmed_at = NOW - timedelta(days=1)
    db.commit()
    task.created_at = NOW
    _add_tasks(db, project, director.CHECKIN_TASKS - 1)  # with this task: 20
    _through_report(db, node)
    _finish_gate_step(db, node, "direct", _direct())

    db.refresh(task)
    assert task.status == "review"
    row = _pending(db, task)
    assert row.action == "budget" and row.payload["checkin"] is True
    assert "20" in row.payload["question"]

    director.answer(db, row, "extend", "계속", NOW, {"tasks": 0, "run_hours": 0, "deadline": None})
    db.refresh(task)
    assert task.status == "done"
    follow = db.query(Task).filter(Task.parent_task_id == task.id).one()
    assert follow.status == "approved"
    later = db.query(Task).filter(Task.project_id == project.id, Task.id > task.id).count()
    assert director.tasks_since_checkin(db, project) == later  # 점검한 작업 이후만 센다 — 새 20개가 시작된다
    assert director.tasks_since_checkin(db, project) < director.CHECKIN_TASKS + 1


def test_under_twenty_tasks_nothing_is_asked(db, world):  # noqa: F811
    node, project, task = world
    director.confirm_charter(db, project, {**CHARTER, "budget": {"max_tasks": 100}}, NOW)
    _add_tasks(db, project, 5)
    _through_report(db, node)
    _finish_gate_step(db, node, "direct", _direct())
    db.refresh(task)
    assert task.status == "done"
