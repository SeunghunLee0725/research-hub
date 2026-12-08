import pytest

from hub import operator_worker
from hub.config import Settings
from hub.services import router
from hub.db.models import Event, Step
from hub.services import leasing, scheduler, tasks
from tests.conftest import NOW
from tests.test_routing import world  # noqa: F401


@pytest.mark.parametrize("kind", tuple(router.PREFERRED))
def test_codex_only_routes_every_ai_step_to_codex(monkeypatch, kind):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    expected = "none" if kind == "run" else "codex"
    assert router.choose_model(kind, {"codex": 100}, frozenset({"claude"})) == expected


def test_codex_only_does_not_fall_back_to_claude(monkeypatch):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    assert router.alternate("codex") is None
    assert router.alternate("claude") == "codex"


def test_codex_operator_never_invokes_claude(monkeypatch, tmp_path):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    settings = Settings(database_url="unused", session_secret="unused", admin_password_hash="unused",
                        operator_allow_codex=True)  # Codex 운영자는 명시적으로 허용해야 돈다
    monkeypatch.setattr(operator_worker, "invoker", lambda *args: pytest.fail("Claude invoked"))
    monkeypatch.setattr(operator_worker, "codex_invoker", lambda *args: lambda *args: ({"action": "wait"}, None))
    result, error = operator_worker.select_invoker(settings, tmp_path)("prompt", "/result")
    assert error is None
    assert result[operator_worker.MODEL_KEY].startswith("codex/")


def test_invalid_provider_is_rejected(monkeypatch):
    monkeypatch.setenv("HUB_AI_PROVIDER", "typo")
    with pytest.raises(ValueError):
        router.choose_model("plan", {})


def test_codex_auth_failure_waits_without_starting_claude(db, world, monkeypatch):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    node, task = world
    scheduler.tick(db, NOW)
    step = leasing.lease_step(db, node, NOW)
    assert step.model == "codex"
    leasing.complete_step(db, step, node, "failed", None, "auth", NOW)
    scheduler.tick(db, NOW)
    assert all(s.model == "codex" for s in db.query(Step).filter_by(task_id=task.id))
    db.refresh(step)
    assert step.status == "pending" and step.not_before > NOW


def test_explicit_retry_lane_cannot_bypass_codex_only(db, world, monkeypatch):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    node, task = world
    scheduler.tick(db, NOW)
    step = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, step, node, "failed", None, "tool_error", NOW)
    retry = tasks.rerun_failed_step(db, task, step, NOW, model="claude")
    assert retry.model == "codex"


def test_old_claude_step_leases_as_codex_on_codex_only_node(db, world, monkeypatch):
    node, task = world
    scheduler.tick(db, NOW)
    node.labels = [label for label in node.labels if label != "claude"]
    db.commit()
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    step = leasing.lease_step(db, node, NOW)
    assert step is not None and step.model == "codex"


def test_codex_only_does_not_lease_ai_work_to_claude_only_node(db, world, monkeypatch):
    node, task = world
    scheduler.tick(db, NOW)
    node.labels = [label for label in node.labels if label != "codex"]
    db.commit()
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    assert leasing.lease_step(db, node, NOW) is None


def test_operator_auth_failure_is_attributed_to_codex(monkeypatch, caplog):
    monkeypatch.setenv("HUB_AI_PROVIDER", "codex")
    settings = Settings(database_url="unused", session_secret="unused", admin_password_hash="unused")

    def fail(db, now, invoke, model, *args):
        assert model.startswith("codex/")
        raise operator_worker.operator.OperatorLoginExpired("not logged in")

    monkeypatch.setattr(operator_worker.operator, "run_once", fail)
    assert operator_worker.cycle(None, NOW, settings, None) == operator_worker.LOGIN_BACKOFF_CYCLES
    assert "codex login" in caplog.text and "claude login" not in caplog.text


def test_codex_login_event_does_not_request_claude_credentials(db, world):
    _, task = world
    with pytest.raises(operator_worker.operator.OperatorLoginExpired):
        operator_worker.operator._login_expired(db, task, "codex/default", "not logged in")
    event = db.query(Event).filter_by(task_id=task.id).order_by(Event.id.desc()).first()
    assert "codex login" in event.message and "claude login" not in event.message
