from datetime import datetime, timedelta

from sqlalchemy import and_, cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, object_session

from hub.db.models import GATE_KINDS, Event, Node, Project, Step, Task
from hub.services.pipeline import validate_result
from hub.services import router

LEASE = timedelta(minutes=10)


class NotYourStep(Exception):
    pass


def node_labels(node: Node) -> list[str]:
    return [*node.labels, f"node:{node.name}"]


def lease_step(db: Session, node: Node, now: datetime) -> Step | None:
    labels = node_labels(node)
    models = [m for m in ("claude", "codex") if m in labels] + ["none"]
    forced = router.forced_provider()
    if forced:
        models = ["none"] + (["claude", "codex"] if forced in models else [])
    step = db.scalar(
        select(Step).join(Task, Task.id == Step.task_id).join(Project, Project.id == Task.project_id)
        .where(Step.status == "pending", or_(Step.not_before.is_(None), Step.not_before <= now),
               # A task at its result gate is not running, but its approve step still needs a node.
               or_(Task.status == "running",
                   and_(Task.status == "review", Step.kind.in_(GATE_KINDS)),
                   and_(Task.status == "problem", Step.kind == "diagnose")),
               or_(Task.node_id.is_(None), Task.node_id == node.id),
               Project.node_selector.op("<@")(cast(labels, JSONB)), Step.model.in_(models))
        .order_by(Step.id).limit(1).with_for_update(of=Step, skip_locked=True))
    if step is None:
        return None
    task = db.get(Task, step.task_id)
    if forced and step.model != "none":
        step.model = forced
    task.node_id = task.node_id or node.id
    step.status, step.node_id, step.lease_until, step.started_at = "leased", node.id, now + LEASE, now
    db.add(Event(task_id=task.id, step_id=step.id, message=f"{step.kind} 단계 시작 ({node.name})"))
    db.commit()
    return step


def assert_owned(step: Step, node: Node) -> None:
    if step.node_id != node.id or step.status not in ("leased", "running"):
        raise NotYourStep(f"step {step.id} is not leased by {node.name}")


def record_progress(db: Session, step: Step, node: Node, message: str | None, now: datetime) -> None:
    assert_owned(step, node)
    step.status, step.lease_until, step.last_progress_at = "running", now + LEASE, now
    message = (message or "")[:500]
    last = db.scalar(select(Event.message).where(Event.step_id == step.id).order_by(Event.id.desc()).limit(1))
    if message and message != last:  # agent 는 1분마다 로그 마지막 줄을 보낸다 — 같은 줄은 한 번만 기록
        db.add(Event(task_id=step.task_id, step_id=step.id, message=message))
    db.commit()


def complete_step(db: Session, step: Step, node: Node, status: str, result: dict | None,
                  error_class: str | None, now: datetime) -> None:
    assert_owned(step, node)
    step.ended_at, step.lease_until = now, None
    if status == "succeeded":
        try:
            step.output = validate_result(step.kind, result)
            step.status, step.error_class = "succeeded", None
        except ValueError as exc:
            step.status, step.error_class, step.output = "failed", "bad_result", {"raw": result, "error": str(exc)}
    else:
        step.status, step.error_class, step.output = "failed", error_class or "tool_error", result
    level = "info" if step.status == "succeeded" else "warn"
    note = "완료" if step.status == "succeeded" else f"실패 ({step.error_class})"
    db.add(Event(task_id=step.task_id, step_id=step.id, level=level, message=f"{step.kind} 단계 {note}"))
    db.commit()


def step_payload(step: Step, project: Project) -> dict:
    payload = {"id": step.id, "task_id": step.task_id, "kind": step.kind, "model": step.model,
               "attempt": step.attempt, "workdir": project.workdir, **step.input}
    if project.output_mode == "pr":
        title = object_session(step).scalar(select(Task.title).where(Task.id == step.task_id))
        payload["git"] = {"branch": f"rnbd/task-{step.task_id}", "title": f"작업 #{step.task_id} {title}"[:200]}
    return payload
