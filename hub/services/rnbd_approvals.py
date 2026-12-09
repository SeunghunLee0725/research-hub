"""R&BD AI 의 L3 행위 승인.

게이트 통과, 메일 발송, 외부 공유는 여기서만 실행된다. 요청(pending) → 사람의 결정(approved/rejected)
→ 실행(executed) 순서이고, 실행은 approved 인 행을 잠근 채 한 번만 한다. 실행이 실패하면 approved 로 남아
다시 시도할 수 있다. 게이트는 DB 제약으로도 승인 없이 통과 상태가 될 수 없다.
"""
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from hub.db.rnbd import ActionApproval, Gate

Executor = Callable[[Session, ActionApproval], None]


class NotApproved(Exception):
    pass


class NotPending(Exception):
    pass


class NoExecutor(Exception):
    pass


def request(db: Session, action: str, dedup_key: str, payload: dict, summary: str, now: datetime) -> ActionApproval:
    pending = db.scalar(select(ActionApproval).where(ActionApproval.dedup_key == dedup_key,
                                                     ActionApproval.status == "pending"))
    if pending is not None:
        return pending
    approval = ActionApproval(action=action, dedup_key=dedup_key, payload=payload, summary=summary,
                              requested_at=now)
    db.add(approval)
    db.commit()
    return approval


def _locked(db: Session, approval_id: int) -> ActionApproval | None:
    return db.scalar(select(ActionApproval).where(ActionApproval.id == approval_id).with_for_update())


def decide(db: Session, approval_id: int, *, approve: bool, by: str, now: datetime) -> ActionApproval:
    approval = _locked(db, approval_id)
    if approval is None or approval.status != "pending":
        db.rollback()
        raise NotPending(f"승인 요청 {approval_id} 은(는) 결정을 기다리는 상태가 아닙니다")
    approval.status = "approved" if approve else "rejected"
    approval.decided_at, approval.decided_by = now, by
    db.commit()
    return approval


def execute(db: Session, approval_id: int, executors: Mapping[str, Executor], now: datetime) -> ActionApproval:
    approval = _locked(db, approval_id)
    if approval is None or approval.status != "approved":
        db.rollback()
        raise NotApproved(f"승인 요청 {approval_id} 은(는) 승인되지 않았거나 이미 실행했습니다")
    executor = executors.get(approval.action)
    if executor is None:
        db.rollback()
        raise NoExecutor(f"{approval.action} 을(를) 실행할 수단이 없습니다")
    approval.status, approval.executed_at = "executed", now
    try:
        executor(db, approval)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return approval


def expire_stale(db: Session, now: datetime, max_age: timedelta) -> int:
    result = db.execute(update(ActionApproval)
                        .where(ActionApproval.status == "pending", ActionApproval.requested_at < now - max_age)
                        .values(status="expired"))
    db.commit()
    return result.rowcount


def request_gate_pass(db: Session, gate_id: int, now: datetime) -> ActionApproval:
    gate = db.get(Gate, gate_id)
    if gate is None or gate.status != "open":
        raise NotPending(f"게이트 {gate_id} 은(는) 통과를 요청할 수 있는 상태가 아닙니다")
    return request(db, "gate_pass", f"gate:{gate_id}", {"gate_id": gate_id}, f"{gate.code} 통과", now)


def _pass_gate(db: Session, approval: ActionApproval) -> None:
    gate = db.scalar(select(Gate).where(Gate.id == approval.payload["gate_id"]).with_for_update())
    if gate is None or gate.status != "open":
        raise NotPending("게이트가 열려 있지 않습니다")
    gate.status, gate.passed_at, gate.approval_id = "passed", approval.executed_at, approval.id


def default_executors() -> dict[str, Executor]:
    """메일 발송·외부 공유는 단계 C 에서 붙인다. 그 전에는 승인돼도 NoExecutor 로 멈춘다."""
    return {"gate_pass": _pass_gate}
