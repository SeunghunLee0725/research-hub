"""R&BD AI 의 L3 행위(게이트 통과·메일 발송·외부 공유)는 사람이 승인한 뒤에만, 한 번만 실행된다."""
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from hub.db.rnbd import APPROVAL_ACTIONS, ActionApproval, Gate, Product
from hub.services import rnbd_approvals as ap
from tests.conftest import NOW


class Recorder:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, db, approval):
        self.calls.append(approval.payload)
        if self.fail:
            raise RuntimeError("SMTP down")


def _executors(**overrides):
    base = {action: Recorder() for action in APPROVAL_ACTIONS}
    base.update(overrides)
    return base


def test_request_is_pending_and_repeated_requests_reuse_it(db):
    first = ap.request(db, "mail_send", "rfq:12", {"to": "sales@vendor"}, "RFQ 발송", NOW)
    again = ap.request(db, "mail_send", "rfq:12", {"to": "sales@vendor"}, "RFQ 발송", NOW)
    assert first.id == again.id and first.status == "pending"
    assert db.query(ActionApproval).count() == 1


@pytest.mark.parametrize("status", ["pending", "rejected", "expired"])
def test_nothing_runs_unless_approved(db, status):
    approval = ap.request(db, "mail_send", "rfq:1", {"to": "x"}, "s", NOW)
    if status != "pending":
        approval.status, approval.decided_at, approval.decided_by = status, NOW, "h"
        db.commit()
    executors = _executors()
    with pytest.raises(ap.NotApproved):
        ap.execute(db, approval.id, executors, NOW)
    assert all(not r.calls for r in executors.values())


def test_approved_action_runs_once(db):
    approval = ap.request(db, "external_share", "share:7", {"doc": 7}, "s", NOW)
    ap.decide(db, approval.id, approve=True, by="telegram:42", now=NOW)
    executors = _executors()
    ap.execute(db, approval.id, executors, NOW)
    assert executors["external_share"].calls == [{"doc": 7}]
    assert db.get(ActionApproval, approval.id).status == "executed"
    with pytest.raises(ap.NotApproved):
        ap.execute(db, approval.id, executors, NOW)
    assert len(executors["external_share"].calls) == 1


def test_failed_execution_stays_approved_for_a_retry(db):
    approval = ap.request(db, "mail_send", "rfq:2", {"to": "x"}, "s", NOW)
    ap.decide(db, approval.id, approve=True, by="telegram:42", now=NOW)
    with pytest.raises(RuntimeError):
        ap.execute(db, approval.id, _executors(mail_send=Recorder(fail=True)), NOW)
    db.expire_all()
    assert db.get(ActionApproval, approval.id).status == "approved"


def test_decisions_only_apply_to_pending_requests(db):
    approval = ap.request(db, "mail_send", "rfq:3", {}, "s", NOW)
    assert ap.decide(db, approval.id, approve=False, by="telegram:42", now=NOW).status == "rejected"
    with pytest.raises(ap.NotPending):
        ap.decide(db, approval.id, approve=True, by="telegram:42", now=NOW)


def test_old_pending_requests_expire(db):
    old = ap.request(db, "mail_send", "rfq:4", {}, "s", NOW - timedelta(days=4))
    fresh = ap.request(db, "mail_send", "rfq:5", {}, "s", NOW)
    assert ap.expire_stale(db, NOW, max_age=timedelta(days=3)) == 1
    assert db.get(ActionApproval, old.id).status == "expired"
    assert db.get(ActionApproval, fresh.id).status == "pending"


def test_unknown_action_has_no_executor(db):
    approval = ap.request(db, "mail_send", "rfq:6", {}, "s", NOW)
    ap.decide(db, approval.id, approve=True, by="h", now=NOW)
    with pytest.raises(ap.NoExecutor):
        ap.execute(db, approval.id, {}, NOW)


def _gate(db):
    product = Product(slug="qlab-pro", name="Q-Lab Pro")
    db.add(product)
    db.commit()
    gate = Gate(product_id=product.id, code="G1")
    db.add(gate)
    db.commit()
    return gate


def test_a_gate_cannot_be_marked_passed_without_an_approval(db):
    gate = _gate(db)
    gate.status, gate.passed_at = "passed", NOW
    with pytest.raises(IntegrityError):
        db.commit()


def test_gate_passes_only_through_its_approval(db):
    gate = _gate(db)
    approval = ap.request_gate_pass(db, gate.id, NOW)
    assert db.get(Gate, gate.id).status == "open"

    ap.decide(db, approval.id, approve=True, by="telegram:42", now=NOW)
    ap.execute(db, approval.id, ap.default_executors(), NOW)

    db.expire_all()
    passed = db.get(Gate, gate.id)
    assert passed.status == "passed" and passed.approval_id == approval.id and passed.passed_at == NOW


def test_approval_behind_a_passed_gate_cannot_be_deleted(db):
    gate = _gate(db)
    approval = ap.request_gate_pass(db, gate.id, NOW)
    ap.decide(db, approval.id, approve=True, by="h", now=NOW)
    ap.execute(db, approval.id, ap.default_executors(), NOW)
    db.delete(db.get(ActionApproval, approval.id))
    with pytest.raises(IntegrityError):
        db.commit()


def test_no_code_outside_the_approval_service_passes_gates_or_calls_executors():
    """게이트를 통과 상태로 바꾸거나 실행기를 직접 부르는 코드는 승인 서비스 안에만 있어야 한다."""
    import re
    from pathlib import Path
    sets_passed = re.compile(r"""(\.status\s*=\s*|status\s*=\s*)["']passed["']|values\(status=["']passed["']""")
    offenders = [str(path) for path in Path("hub").rglob("*.py")
                 if path.name != "rnbd_approvals.py"
                 and (sets_passed.search(path.read_text()) or "_pass_gate" in path.read_text())]
    assert offenders == []


def test_a_gate_approval_cannot_be_reused_for_another_gate(db):
    gate = _gate(db)
    approval = ap.request_gate_pass(db, gate.id, NOW)
    ap.decide(db, approval.id, approve=True, by="h", now=NOW)
    ap.execute(db, approval.id, ap.default_executors(), NOW)
    other = Gate(product_id=gate.product_id, code="G2", status="passed", passed_at=NOW, approval_id=approval.id)
    db.add(other)
    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_a_decision_records_when_it_was_made(db, status):
    db.add(ActionApproval(action="mail_send", dedup_key="d", payload={}, status=status))
    with pytest.raises(IntegrityError):
        db.commit()


def test_approved_but_unexecuted_requests_are_retried(db):
    gate = _gate(db)
    approval = ap.request_gate_pass(db, gate.id, NOW)
    ap.decide(db, approval.id, approve=True, by="h", now=NOW)
    flaky = Recorder(fail=True)
    with pytest.raises(RuntimeError):
        ap.execute(db, approval.id, {"gate_pass": flaky}, NOW)

    done = ap.retry_approved(db, ap.default_executors(), NOW)
    assert done == [approval.id]
    db.expire_all()
    assert db.get(Gate, gate.id).status == "passed"


def test_retry_skips_requests_whose_executor_is_missing_or_failing(db):
    approval = ap.request(db, "mail_send", "rfq:9", {}, "s", NOW)
    ap.decide(db, approval.id, approve=True, by="h", now=NOW)
    assert ap.retry_approved(db, {}, NOW) == []
    assert ap.retry_approved(db, {"mail_send": Recorder(fail=True)}, NOW) == []
    db.expire_all()
    assert db.get(ActionApproval, approval.id).status == "approved"
