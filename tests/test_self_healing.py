"""작업 #221(2026-11-30): 폐기된 Claude 토큰으로 diagnose 가 auth 실패한 채 멈췄다. 같은 문제가 다시 생겨도
허브가 스스로 굴러가야 한다 — 진단도 다른 레인으로 넘어가고, 방금 로그인이 막힌 레인은 피하며,
에이전트는 바뀐 토큰을 재시작 없이 읽는다."""
from datetime import timedelta

import pytest

from hub.db.models import Node, Project, Step
from hub.services import leasing, scheduler, tasks
from tests.conftest import NOW

LOGGED_IN = {"logged_in": True, "auth_method": "oauth_token", "subscription": "max", "error": None}
PLAN = {"summary": "s", "approach": ["a"], "needs_implement": False,
        "run": {"command": "bash run.sh", "timeout_hours": 1}}
REVOKED = {"message": "Failed to authenticate. API Error: 401 OAuth access token has been revoked."}
DIAGNOSIS = {"cause": "c", "fix": "f", "confidence": "low", "risk": "r", "retry_after_fix": True}


@pytest.fixture()
def world(db):
    node = Node(name="shlee-a4000", token_hash="a" * 64, labels=["gpu", "claude", "codex"],
                logins={"claude": LOGGED_IN, "codex": LOGGED_IN})
    project = Project(slug="sunje", name="선제", workdir="/w", node_selector=["node:shlee-a4000"])
    db.add_all([node, project])
    db.commit()
    task = tasks.create_task(db, project, "표면 최대 전계", "o", None)
    tasks.approve_start(db, task, NOW)
    return node, project, task


def _run_fails(db, node, task, plan_model_fails=False):
    scheduler.tick(db, NOW)
    plan = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, plan, node, "succeeded", PLAN, None, NOW)
    scheduler.tick(db, NOW)
    run = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, run, node, "failed", {"exit_code": 134, "log_tail": "stack smashing"},
                          "exit_nonzero", NOW)
    scheduler.tick(db, NOW)
    db.refresh(task)
    assert task.status == "problem"


def test_a_diagnose_that_hit_a_dead_login_moves_to_the_other_lane(db, world):
    node, _, task = world
    _run_fails(db, node, task)
    scheduler.tick(db, NOW)
    first = leasing.lease_step(db, node, NOW)
    assert first.kind == "diagnose" and first.model == "claude"
    leasing.complete_step(db, first, node, "failed", REVOKED, "auth", NOW)
    scheduler.tick(db, NOW)

    second = leasing.lease_step(db, node, NOW)
    assert second is not None and second.kind == "diagnose" and second.model == "codex"
    assert second.seq == first.seq and second.attempt == first.attempt + 1
    leasing.complete_step(db, second, node, "succeeded", {**DIAGNOSIS, "_meta": {"model": "gpt-5.6-sol"}},
                          None, NOW)
    scheduler.tick(db, NOW)
    assert db.query(Step).filter(Step.task_id == task.id, Step.kind == "diagnose").count() == 2


def test_a_diagnose_with_both_lanes_logged_out_waits_and_tries_again(db, world):
    node, _, task = world
    _run_fails(db, node, task)
    for _ in range(2):
        scheduler.tick(db, NOW)
        step = leasing.lease_step(db, node, NOW)
        assert step.kind == "diagnose"
        leasing.complete_step(db, step, node, "failed", REVOKED, "auth", NOW)
    scheduler.tick(db, NOW)
    assert leasing.lease_step(db, node, NOW) is None
    later = NOW + scheduler.SESSION_LIMIT_WAIT
    scheduler.tick(db, later)
    again = leasing.lease_step(db, node, later)
    assert again is not None and again.kind == "diagnose"


def test_a_lane_that_just_failed_login_on_the_only_machine_is_skipped(db, world):
    node, project, task = world
    scheduler.tick(db, NOW)
    plan = leasing.lease_step(db, node, NOW)
    assert plan.model == "claude"
    leasing.complete_step(db, plan, node, "failed", REVOKED, "auth", NOW)
    # the login probe still says "logged in" — a revoked token looks fine to `claude auth status`
    assert scheduler.available_models(db, project, NOW) == frozenset({"codex"})
    assert scheduler.available_models(db, project, NOW + scheduler.AUTH_FAILURE_MEMORY + timedelta(minutes=1)) \
        == frozenset({"claude", "codex"})


def test_a_later_success_clears_the_login_failure(db, world):
    node, project, task = world
    scheduler.tick(db, NOW)
    plan = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, plan, node, "failed", REVOKED, "auth", NOW)
    later = NOW + timedelta(minutes=5)
    db.add(Step(task_id=task.id, seq=9, kind="analyze", model="claude", status="succeeded", node_id=node.id,
                ended_at=later, input={}))
    db.commit()
    assert scheduler.available_models(db, project, later) == frozenset({"claude", "codex"})


def test_the_agent_picks_up_a_new_login_token_without_a_restart(tmp_path):
    from agent.main import reload_login_token

    env = tmp_path / "agent.env"
    env.write_text("HUB_URL=http://h\nHUB_NODE_TOKEN=t\nAGENT_CLAUDE_OAUTH_TOKEN=old\n")
    environ = {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "old"}
    assert reload_login_token(env, environ) is None
    env.write_text("HUB_URL=http://h\nHUB_NODE_TOKEN=t\nAGENT_CLAUDE_OAUTH_TOKEN=new\n")
    assert reload_login_token(env, environ) == "new"
    env.write_text("broken")
    assert reload_login_token(env, environ) is None  # a half-written file keeps the token we have
