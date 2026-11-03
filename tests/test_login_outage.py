"""A machine whose Claude login expired must not burn a task's attempts: the other lane takes the step, or the step
waits. The web "재시도" also has to work after a diagnose step was recorded."""
import pytest

from hub.db.models import Event, Node, Project, Step, Task
from hub.services import leasing, router, scheduler, tasks
from tests.conftest import NOW

LOGGED_OUT = {"logged_in": False, "auth_method": "none", "subscription": None, "error": None}
LOGGED_IN = {"logged_in": True, "auth_method": "claude.ai", "subscription": "max", "error": None}
PLAN = {"summary": "s", "approach": ["a"], "needs_implement": False, "run": None}


@pytest.fixture()
def world(db):
    node = Node(name="spark-dbb1", token_hash="a" * 64, labels=["gpu", "claude", "codex"],
                logins={"claude": LOGGED_IN, "codex": LOGGED_IN})
    project = Project(slug="plasma-kg", name="플라즈마 KG", workdir="/w", node_selector=["node:spark-dbb1"])
    db.add_all([node, project])
    db.commit()
    task = tasks.create_task(db, project, "검색 시험 정리", "o", None)
    tasks.approve_start(db, task, NOW)
    return node, project, task


def _log_out(db, node, lane):
    node.logins = {**node.logins, lane: LOGGED_OUT}
    db.commit()


def test_router_prefers_a_lane_with_a_working_login():
    assert router.choose_model("plan", {}, frozenset({"codex"})) == "codex"
    assert router.choose_model("verify", {}, frozenset({"claude"})) == "claude"
    assert router.choose_model("plan", {}, frozenset({"claude", "codex"})) == "claude"
    assert router.choose_model("plan", {}, frozenset()) == "claude"  # nothing works: keep the default
    assert router.choose_model("run", {}, frozenset()) == "none"


def test_available_models_reads_the_project_machines(db, world):
    node, project, _ = world
    assert scheduler.available_models(db, project) == frozenset({"claude", "codex"})
    _log_out(db, node, "claude")
    assert scheduler.available_models(db, project) == frozenset({"codex"})
    other = Project(slug="x", name="x", workdir="/x", node_selector=["node:nowhere"])
    db.add(other)
    db.commit()
    assert scheduler.available_models(db, other) == frozenset({"claude", "codex"})


def test_a_new_step_skips_the_logged_out_lane(db, world):
    node, _, task = world
    _log_out(db, node, "claude")
    scheduler.tick(db, NOW)
    step = leasing.lease_step(db, node, NOW)
    assert step.kind == "plan" and step.model == "codex"


def test_an_expired_login_switches_lane_then_waits_instead_of_failing_the_task(db, world):
    node, _, task = world
    scheduler.tick(db, NOW)
    step = leasing.lease_step(db, node, NOW)
    assert step.model == "claude"
    leasing.complete_step(db, step, node, "failed",
                          {"message": "Failed to authenticate: OAuth session expired and could not be refreshed"},
                          "auth", NOW)
    scheduler.tick(db, NOW)
    switched = leasing.lease_step(db, node, NOW)
    assert switched.kind == "plan" and switched.model == "codex" and switched.attempt == 2
    leasing.complete_step(db, switched, node, "failed", {"message": "401 unauthorized"}, "auth", NOW)
    scheduler.tick(db, NOW)

    db.refresh(task)
    assert task.status == "running"  # not "problem": a login comes back, attempts do not
    waiting = db.query(Step).filter(Step.id == switched.id).one()
    assert waiting.status == "pending" and waiting.not_before == NOW + scheduler.SESSION_LIMIT_WAIT
    assert any("모델 로그인 문제 — 30분 뒤 재시도" in e.message for e in db.query(Event).filter(Event.task_id == task.id))
    assert leasing.lease_step(db, node, NOW) is None
    assert leasing.lease_step(db, node, NOW + scheduler.SESSION_LIMIT_WAIT).id == switched.id


def _stop_with_a_failed_diagnosis(db, node, task):
    scheduler.tick(db, NOW)
    for _ in range(3):
        step = leasing.lease_step(db, node, NOW)
        leasing.complete_step(db, step, node, "failed", {"message": "boom"}, "tool_error", NOW)
        scheduler.tick(db, NOW)
    db.refresh(task)
    assert task.status == "problem"
    scheduler.tick(db, NOW)
    diagnose = leasing.lease_step(db, node, NOW)
    assert diagnose.kind == "diagnose"
    leasing.complete_step(db, diagnose, node, "failed", {"message": "boom"}, "tool_error", NOW)
    scheduler.tick(db, NOW)
    db.refresh(task)
    assert task.status == "problem"


def test_retry_after_a_failed_diagnosis_reruns_the_stage_not_the_diagnosis(db, world):
    node, _, task = world
    _stop_with_a_failed_diagnosis(db, node, task)
    tasks.retry_problem(db, task, NOW)
    db.refresh(task)
    assert task.status == "running"
    scheduler.tick(db, NOW)
    db.refresh(task)
    assert task.status == "running"  # the old 3 failed attempts do not count against the fresh run
    rerun = leasing.lease_step(db, node, NOW)
    assert rerun.kind == "plan" and rerun.attempt == 1
    leasing.complete_step(db, rerun, node, "succeeded", PLAN, None, NOW)
    scheduler.tick(db, NOW)
    assert leasing.lease_step(db, node, NOW).kind == "analyze"


def test_retry_reroutes_to_the_lane_that_still_works(db, world):
    node, _, task = world
    _stop_with_a_failed_diagnosis(db, node, task)
    _log_out(db, node, "claude")
    failed = tasks.last_pipeline_step(db, task)
    assert failed.kind == "plan" and failed.model == "claude"
    tasks.retry_problem(db, task, NOW)  # no lane given: today's logins decide
    assert leasing.lease_step(db, node, NOW).model == "codex"
