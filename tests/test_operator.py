"""The hub operator: a model on the hub looks at tasks that stay stuck and gets them going, or says what a person
must do. Each test feeds it a canned decision in place of the real Claude call."""
from datetime import timedelta
from pathlib import Path

import pytest

from hub.db.models import Approval, Event, Node, OperatorDecision, Project, Step, Task
from hub.services import leasing, notify, operator, scheduler, tasks
from hub.services.operator_schemas import validate_operator_result
from tests.conftest import NOW
from tests.test_login_outage import LOGGED_IN, LOGGED_OUT, PLAN
from tests.test_notify import FakeSender

MODEL = "claude-fable-5-1"
AUTH = {"message": "Failed to authenticate: OAuth session expired and could not be refreshed"}
RETRY = {"diagnosis": "spark-dbb1 의 Claude 로그인이 만료됐고 Codex 는 살아 있다", "category": "infra",
         "action": "retry", "confidence": "high", "model": "codex"}
FIX = {"diagnosis": "run.sh 가 없는 모듈을 부른다", "category": "task", "action": "fix", "confidence": "high",
       "fix": "run.sh 의 pytest 호출을 python -m unittest 로 바꾼다"}
WAIT = {"diagnosis": "두 레인 모두 로그인 만료", "category": "infra", "action": "wait", "wait_minutes": 60,
        "human_message": "spark-dbb1 에서 `claude login` 을 실행해 주세요"}
ESCALATE = {"diagnosis": "데이터 삭제가 필요하다", "category": "task", "action": "escalate",
            "human_message": "raw/ 폴더를 지워도 되는지 결정"}


class Canned:
    def __init__(self, *results, error=None):
        self.results, self.error, self.prompts = list(results), error, []

    def __call__(self, prompt, result_path):
        self.prompts.append((prompt, result_path))
        if self.error:
            return None, self.error
        return (self.results.pop(0) if self.results else None), None


@pytest.fixture()
def world(db):
    node = Node(name="spark-dbb1", token_hash="a" * 64, labels=["gpu", "claude", "codex"],
                logins={"claude": LOGGED_OUT, "codex": LOGGED_IN})
    project = Project(slug="plasma-kg", name="플라즈마 KG", workdir="/w", node_selector=["node:spark-dbb1"])
    db.add_all([node, project])
    db.commit()
    task = tasks.create_task(db, project, "검색 시험 정리", "o", None)
    tasks.approve_start(db, task, NOW)
    return node, project, task


def _stuck(db, node, task, error_class="tool_error", result=AUTH):
    """Three failed plan attempts and a failed diagnose step: the shape of the November outage."""
    scheduler.tick(db, NOW)
    for _ in range(3):
        step = leasing.lease_step(db, node, NOW)
        leasing.complete_step(db, step, node, "failed", result, error_class, NOW)
        scheduler.tick(db, NOW)
    scheduler.tick(db, NOW)
    diagnose = leasing.lease_step(db, node, NOW)
    assert diagnose.kind == "diagnose"
    leasing.complete_step(db, diagnose, node, "failed", result, error_class, NOW)
    scheduler.tick(db, NOW)
    db.refresh(task)
    assert task.status == "problem"


def _run(db, invoke, tmp_path, now=NOW, after=timedelta(0), limit=3):
    return operator.run_once(db, now, invoke, MODEL, Path(tmp_path), after, limit, offline_after=90)


def test_nothing_to_do_when_no_task_is_stuck(db, world, tmp_path):
    assert _run(db, Canned(RETRY), tmp_path) is None


def test_the_brief_carries_failures_machines_and_the_answer_format(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    invoke = Canned(RETRY)
    _run(db, invoke, tmp_path)
    prompt, result_path = invoke.prompts[0]
    assert "실행 오류" in prompt and "OAuth session expired" in prompt
    assert '"logged_out"' in prompt and "spark-dbb1" in prompt
    assert result_path.startswith(str(tmp_path))
    assert result_path.rsplit("/", 1)[-1] in prompt and str(tmp_path) not in prompt  # 경로를 주지 않는다: 쓰지 않으므로
    assert "JSON 객체 하나" in prompt
    assert "operator_limit" in prompt


def test_a_quiet_period_is_respected(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    invoke = Canned(RETRY)
    assert _run(db, invoke, tmp_path, after=timedelta(hours=1)) is None  # events were written just now
    assert invoke.prompts == []


def test_retry_on_the_other_lane_gets_the_task_going(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    row = _run(db, Canned(RETRY), tmp_path)
    assert row.action == "retry" and row.status == "applied" and row.model == MODEL
    db.refresh(task)
    assert task.status == "running"
    step = leasing.lease_step(db, node, NOW)
    assert step.kind == "plan" and step.model == "codex" and step.attempt == 1
    assert any("운영자(claude-fable-5-1) 판단" in e.message for e in db.query(Event).filter(Event.task_id == task.id))
    leasing.complete_step(db, step, node, "succeeded", PLAN, None, NOW)
    scheduler.tick(db, NOW)
    assert leasing.lease_step(db, node, NOW).kind == "analyze"


def test_a_note_for_the_agent_lands_in_the_prompt(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    _run(db, Canned({**RETRY, "note_for_agent": "pytest 대신 unittest 를 쓴다"}), tmp_path)
    step = leasing.lease_step(db, node, NOW)
    assert "운영자 메모 (operator:claude-fable-5-1)" in step.input["prompt"]
    assert "pytest 대신 unittest 를 쓴다" in step.input["prompt"]


def test_a_confident_fix_is_applied_by_the_operator(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    row = _run(db, Canned(FIX), tmp_path)
    assert row.action == "fix" and row.status == "applied"
    db.refresh(task)
    assert task.status == "running"
    approval = db.query(Approval).filter(Approval.kind == "fix").one()
    assert approval.status == "approved" and approval.decided_by == "operator:claude-fable-5-1"
    step = leasing.lease_step(db, node, NOW)
    assert step.kind == "plan" and FIX["fix"] in step.input["prompt"]


def test_a_low_confidence_fix_waits_for_the_researcher(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    row = _run(db, Canned({**FIX, "confidence": "low"}), tmp_path)
    assert row.status == "escalated" and row.human_message
    db.refresh(task)
    assert task.status == "problem"
    assert db.query(Approval).filter(Approval.kind == "fix").one().status == "pending"


def test_wait_holds_the_task_and_tells_the_person_what_to_do(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    invoke = Canned(WAIT, RETRY)
    row = _run(db, invoke, tmp_path)
    assert row.status == "waiting" and row.not_before == NOW + timedelta(minutes=60)
    db.refresh(task)
    assert task.status == "problem"
    sender = FakeSender()
    notify.deliver(db, NOW, sender, "http://hub:8020", offline_after_seconds=90)
    texts = [t for t in sender.sent if "운영자 판단" in t]
    assert len(texts) == 1 and "claude login" in texts[0] and "/tasks/" in texts[0]

    assert _run(db, invoke, tmp_path, now=NOW + timedelta(minutes=30)) is None  # still waiting
    again = _run(db, invoke, tmp_path, now=NOW + timedelta(minutes=61))
    assert again is not None and again.action == "retry"


def test_escalation_reaches_the_person_once(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    row = _run(db, Canned(ESCALATE), tmp_path)
    assert row.status == "escalated"
    sender = FakeSender()
    notify.deliver(db, NOW, sender, "http://hub:8020", offline_after_seconds=90)
    notify.deliver(db, NOW, sender, "http://hub:8020", offline_after_seconds=90)
    assert sum("raw/ 폴더" in t for t in sender.sent) == 1


def test_a_pending_fix_the_person_never_answered_is_superseded(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    db.add(Approval(task_id=task.id, kind="fix", status="pending", choice={"cause": "c", "fix": "f",
                                                                             "confidence": "low"}))
    db.commit()
    _run(db, Canned(RETRY), tmp_path)
    rows = db.query(Approval).filter(Approval.kind == "fix").all()
    assert [r.status for r in rows] == ["rejected"] and rows[0].decided_by == "operator:claude-fable-5-1"
    db.refresh(task)
    assert task.status == "running"


def test_after_the_limit_the_operator_stops_and_escalates_once(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    for _ in range(2):
        _run(db, Canned(WAIT), tmp_path, limit=2)
        db.query(OperatorDecision).update({"not_before": None})
        db.commit()
    assert _run(db, Canned(RETRY), tmp_path, limit=2) is None
    rows = db.query(OperatorDecision).order_by(OperatorDecision.id).all()
    assert [r.action for r in rows] == ["wait", "wait", "escalate"]
    assert "2회 개입" in rows[-1].human_message
    assert _run(db, Canned(RETRY), tmp_path, limit=2) is None
    assert db.query(OperatorDecision).count() == 3


def test_a_failed_call_is_recorded_and_counts(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    row = _run(db, Canned(error="30분 제한 초과"), tmp_path)
    assert row.status == "failed" and "호출 실패" in row.diagnosis
    assert any(e.level == "warn" and "운영자" in e.message for e in db.query(Event).filter(Event.task_id == task.id))
    bad = _run(db, Canned({"action": "retry"}), tmp_path)
    assert bad.status == "failed" and "형식 오류" in bad.diagnosis
    assert db.query(OperatorDecision).count() == 2


def test_the_operators_own_expired_login_does_not_count_against_the_task(db, world, tmp_path):
    node, _, task = world
    _stuck(db, node, task)
    with pytest.raises(operator.OperatorLoginExpired):
        _run(db, Canned(error="Failed to authenticate: OAuth session expired and could not be refreshed"), tmp_path)
    assert db.query(OperatorDecision).count() == 0
    assert any("HUB_OPERATOR_OAUTH_TOKEN" in e.message for e in db.query(Event).filter(Event.task_id == task.id))
    assert _run(db, Canned(RETRY), tmp_path).status == "applied"  # a working login picks up right where it was


def test_a_running_diagnosis_is_left_alone(db, world, tmp_path):
    node, _, task = world
    scheduler.tick(db, NOW)
    for _ in range(3):
        step = leasing.lease_step(db, node, NOW)
        leasing.complete_step(db, step, node, "failed", AUTH, "tool_error", NOW)
        scheduler.tick(db, NOW)
    scheduler.tick(db, NOW)  # a diagnose step is now pending for the node
    assert db.query(Step).filter(Step.kind == "diagnose", Step.status == "pending").count() == 1
    assert _run(db, Canned(RETRY), tmp_path) is None


def test_operator_result_rules():
    assert validate_operator_result(WAIT).wait_minutes == 60
    assert validate_operator_result({**WAIT, "wait_minutes": None}).wait_minutes == 30
    with pytest.raises(ValueError, match="fix"):
        validate_operator_result({"diagnosis": "d", "action": "fix"})
    with pytest.raises(ValueError, match="human_message"):
        validate_operator_result({"diagnosis": "d", "action": "escalate"})


def test_a_closed_or_hands_off_project_is_skipped(db, world, tmp_path):
    node, project, task = world
    _stuck(db, node, task)
    project.auto_diagnose = False
    db.commit()
    assert _run(db, Canned(RETRY), tmp_path) is None
