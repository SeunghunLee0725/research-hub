"""작업 #221(2026-11-30): 헌장 결과가 boundaries 17개로 형식 검사(최대 12)에 걸렸는데, 재시도 프롬프트에
그 오류가 없어 모델이 같은 답을 두 번 더 내고 사람 대기로 멈췄다. 형식 오류로 다시 도는 단계는 직전 오류를 받는다."""
from hub.db.models import Step
from hub.services import leasing, scheduler
from hub.services.pipeline import retry_input
from tests.conftest import NOW
from tests.test_director import _through_report, world  # noqa: F401

TOO_MANY = {"charter": {"question": "q", "boundaries": [f"b{i}" for i in range(17)]}}


def test_retry_input_carries_the_validation_error_once():
    step = Step(kind="plan", model="claude", input={"prompt": "원래 지시"}, error_class="bad_result",
                output={"raw": {}, "error": "plan 결과 형식 오류: approach — Field required"})
    first = retry_input(step)
    assert first["prompt"].startswith("원래 지시") and "approach — Field required" in first["prompt"]
    again = retry_input(Step(kind="plan", model="claude", input=first, error_class="bad_result",
                             output={"error": "plan 결과 형식 오류: summary — too long"}))
    assert again["prompt"].count("직전 시도") == 1 and "summary — too long" in again["prompt"]
    assert "approach — Field required" not in again["prompt"]
    assert step.input == {"prompt": "원래 지시"}  # the failed step keeps what it ran with


def test_other_failures_retry_with_the_same_input():
    step = Step(kind="plan", model="claude", input={"prompt": "p"}, error_class="timeout", output=None)
    assert retry_input(step) == {"prompt": "p"}


def test_a_charter_retry_sees_why_the_last_one_was_rejected(db, world):  # noqa: F811
    node, project, task = world
    _through_report(db, node)
    charter = leasing.lease_step(db, node, NOW)
    assert charter.kind == "charter"
    leasing.complete_step(db, charter, node, "succeeded", TOO_MANY, None, NOW)
    scheduler.tick(db, NOW)
    retry = leasing.lease_step(db, node, NOW)
    assert retry.kind == "charter" and retry.attempt == 2
    assert "boundaries" in retry.input["prompt"] and "직전 시도" in retry.input["prompt"]


def test_a_pipeline_retry_sees_why_the_last_one_was_rejected(db, world):  # noqa: F811
    node, _, task = world
    scheduler.tick(db, NOW)
    plan = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, plan, node, "succeeded", {"summary": "s"}, None, NOW)
    scheduler.tick(db, NOW)
    retry = leasing.lease_step(db, node, NOW)
    assert retry.kind == "plan" and retry.attempt == 2 and "직전 시도" in retry.input["prompt"]
