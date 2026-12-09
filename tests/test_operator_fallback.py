"""작업 #221(2026-11-30): 허브의 Claude 장기 토큰이 폐기되자 운영자도 멈췄다. 운영자는 Claude 로그인이 막히면
Codex 로 판단하고, 판단한 모델을 기록한다."""
from datetime import timedelta
from pathlib import Path

from hub import operator_worker
from hub.db.models import OperatorDecision
from hub.services import operator
from tests.conftest import NOW
from tests.test_operator import MODEL, RETRY, Canned, _stuck, world  # noqa: F401

REVOKED = "Failed to authenticate. API Error: 401 OAuth access token has been revoked."


def test_a_dead_claude_login_hands_the_judgement_to_codex():
    claude, codex = Canned(error=REVOKED), Canned(RETRY)
    invoke = operator_worker.with_fallback(claude, codex, "codex/gpt-5.6-sol")
    result, error = invoke("p", "/r.json")
    assert error is None and result == {**RETRY, operator_worker.MODEL_KEY: "codex/gpt-5.6-sol"}
    assert codex.prompts == [("p", "/r.json")]


def test_other_claude_failures_do_not_switch():
    claude, codex = Canned(error="30분 제한 초과"), Canned(RETRY)
    assert operator_worker.with_fallback(claude, codex, "codex")("p", "/r") == (None, "30분 제한 초과")
    assert codex.prompts == []


def test_when_codex_fails_too_the_login_error_stands_so_the_operator_backs_off():
    invoke = operator_worker.with_fallback(Canned(error=REVOKED), Canned(error="codex rc=1"), "codex")
    assert invoke("p", "/r") == (None, REVOKED)


def test_the_decision_records_the_model_that_judged(db, world, tmp_path):  # noqa: F811
    node, _, task = world
    _stuck(db, node, task)
    invoke = operator_worker.with_fallback(Canned(error=REVOKED), Canned(RETRY), "codex/gpt-5.6-sol")
    row = operator.run_once(db, NOW, invoke, MODEL, Path(tmp_path), timedelta(0), 3, offline_after=90)
    assert row.status == "applied" and row.model == "codex/gpt-5.6-sol"
    assert db.query(OperatorDecision).one().model == "codex/gpt-5.6-sol"


def test_codex_command_saves_its_answer_without_write_access():
    cmd = operator_worker.build_codex_command("/c", "gpt-5.6-sol", "/state", "/state/r.json")
    assert cmd[:4] == ["/c", "exec", "-m", "gpt-5.6-sol"]
    assert cmd[cmd.index("-s") + 1] == "read-only" and cmd[cmd.index("-o") + 1] == "/state/r.json"
    assert cmd[cmd.index("-C") + 1] == "/state" and cmd[-1] == "-"
    assert "danger-full-access" not in cmd
