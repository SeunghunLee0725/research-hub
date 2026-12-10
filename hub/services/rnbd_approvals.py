"""R&BD AI 의 L3 행위 승인.

게이트 통과, 메일 발송, 외부 공유는 여기서만 실행된다. 요청(pending) → 사람의 결정(approved/rejected)
→ 실행(executed) 순서이고, 실행은 approved 인 행을 잠근 채 한 번만 한다. 실행이 실패하면 approved 로 남아
다시 시도할 수 있다. 게이트는 DB 제약으로도 승인 없이 통과 상태가 될 수 없다.
"""
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

import logging

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hub.db.rnbd import ActionApproval, Gate, Product

Executor = Callable[[Session, ActionApproval], None]
log = logging.getLogger(__name__)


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
    try:
        db.commit()
    except IntegrityError:
        # 같은 dedup_key 를 동시에 요청한 쪽이 먼저 넣었다. 그 행을 돌려준다.
        db.rollback()
        return db.scalar(select(ActionApproval).where(ActionApproval.dedup_key == dedup_key,
                                                      ActionApproval.status == "pending"))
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
    # 지금 실행기는 DB 만 바꾸므로 표시와 실행이 한 트랜잭션에 묶인다. 메일처럼 되돌릴 수 없는 일은
    # 단계 C 에서 outbox 에 쓰는 실행기로 붙여, 커밋 실패 뒤 재시도가 두 번 보내지 않게 한다.
    approval.status, approval.executed_at = "executed", now
    try:
        executor(db, approval)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return approval


def retry_approved(db: Session, executors: Mapping[str, Executor], now: datetime) -> list[int]:
    """승인됐지만 실행되지 않은 요청을 다시 실행한다(실행 실패, 결정과 실행 사이의 중단)."""
    ids = db.scalars(select(ActionApproval.id).where(ActionApproval.status == "approved")
                     .order_by(ActionApproval.id)).all()
    done = []
    for approval_id in ids:
        try:
            execute(db, approval_id, executors, now)
            done.append(approval_id)
        except (NotApproved, NoExecutor):
            continue
        except Exception:
            log.exception("승인 요청 %s 재실행 실패", approval_id)
    return done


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
    db.flush()
    from hub.services import rnbd_products  # 제품 서비스가 이 모듈을 쓰므로 여기서 불러온다
    product = db.get(Product, gate.product_id)
    rnbd_products.propose_unlocked(db, product, gate.code)


def default_executors() -> dict[str, Executor]:
    """메일 발송·외부 공유는 단계 C 에서 붙인다. 그 전에는 승인돼도 NoExecutor 로 멈춘다."""
    return {"gate_pass": _pass_gate}
