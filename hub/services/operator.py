"""Hub operator: when a task stays in "problem" — the node-side diagnosis failed, or its fixes did not help — a Claude
model run on the hub itself reads the whole record, may inspect logs, and picks one action the hub carries out.

It is the layer above the per-task diagnose step: it can see machines, logins and quota, and it still works when the
nodes' own Claude logins have expired (its login is the hub's). Interventions per task are capped; after that the
researcher is told exactly what is needed."""
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hub.db.models import Approval, Event, HumanRequest, Node, OperatorDecision, Project, Step, Task
from hub.services import tasks as task_service
from hub.services.leasing import node_labels
from hub.services.operator_prompts import build_operator_prompt
from hub.services.operator_schemas import OperatorResult, validate_operator_result
from hub.services.overview import login_badge, node_state
from hub.services.scheduler import AGENT_FIX_LIMIT, ERROR_LABELS, quota_usage

log = logging.getLogger("research-hub")
Invoke = Callable[[str, str], tuple[dict | None, str | None]]  # (prompt, result_path) -> (result, error)
IN_FLIGHT = ("pending", "leased", "running")
LOGIN_NEEDLES = ("authenticate", "authentication", "oauth", "not logged in", "/login", "invalid api key")
LOGIN_HELP = ("허브 머신의 Claude 로그인이 만료됐다 — 허브 .env 에 HUB_OPERATOR_OAUTH_TOKEN(`claude setup-token`)을 넣거나 "
              "허브 머신에서 `claude login` 을 실행해야 운영자가 돈다")


MODEL_KEY = "_operator_model"  # set by a fallback invoker when a model other than the configured one judged


class OperatorLoginExpired(Exception):
    """The operator's own Claude login failed; the task was not judged, so nothing counts against it."""


def label(model: str) -> str:
    return f"operator:{model}"


def _decisions(db: Session, task: Task) -> list[OperatorDecision]:
    return db.scalars(select(OperatorDecision).where(OperatorDecision.task_id == task.id)
                      .order_by(OperatorDecision.id)).all()


def _last_activity(db: Session, task: Task) -> datetime | None:
    return db.scalar(select(func.max(Event.at)).where(Event.task_id == task.id)) or task.updated_at


def _at_limit(db: Session, task: Task, rows: list[OperatorDecision], limit: int, model: str) -> bool:
    """Past the cap, one escalation is recorded (it becomes the Telegram message) and the task is left alone."""
    if len(rows) < limit:
        return False
    if rows[-1].status != "escalated":
        message = f"운영자가 {len(rows)}회 개입했지만 풀리지 않았다 — 연구자가 작업 기록을 보고 결정해야 한다"
        db.add(OperatorDecision(task_id=task.id, model=model, action="escalate", status="escalated",
                                diagnosis=rows[-1].diagnosis, human_message=message))
        db.add(Event(task_id=task.id, level="warn", message=f"운영자: {message}"))
        db.commit()
    return True


def due_task(db: Session, now: datetime, after: timedelta, limit: int, model: str) -> Task | None:
    """The problem task that has sat quietly the longest, unless something is already being done about it."""
    rows = db.execute(select(Task).join(Project, Project.id == Task.project_id)
                      .where(Task.status == "problem", Project.closed_at.is_(None), Project.auto_diagnose.is_(True))
                      .order_by(Task.updated_at)).scalars().all()
    for task in rows:
        if db.scalar(select(Step.id).where(Step.task_id == task.id, Step.status.in_(IN_FLIGHT)).limit(1)):
            continue
        decisions = _decisions(db, task)
        if decisions and decisions[-1].status == "waiting" and decisions[-1].not_before \
                and decisions[-1].not_before > now:
            continue
        if _at_limit(db, task, decisions, limit, model):
            continue
        last = _last_activity(db, task)
        if after > timedelta(0) and last is not None and now - last < after:
            continue
        return task
    return None


def _step_view(step: Step, node_names: dict[int, str]) -> dict:
    out = step.output or {}
    view = {"id": step.id, "seq": step.seq, "kind": step.kind, "model": step.model, "attempt": step.attempt,
            "status": step.status, "node": node_names.get(step.node_id), "started_at": step.started_at,
            "ended_at": step.ended_at}
    if step.status == "failed":
        view["error"] = ERROR_LABELS.get(step.error_class, step.error_class)
        view["error_class"] = step.error_class
        view["message"] = str(out.get("message") or out.get("error") or "")[-1200:]
        view["log_tail"] = str(out.get("log_tail") or "")[-1500:]
        view["command"] = (step.input or {}).get("command")
        view["exit_code"] = out.get("exit_code")
    elif step.status == "succeeded":
        view["summary"] = str(out.get("summary") or out.get("cause") or "")[:600]
    return view


def _node_view(node: Node, now: datetime, offline_after: int) -> dict:
    logins = node.logins or {}
    return {"name": node.name, "hostname": node.hostname, "labels": node.labels,
            "state": node_state(node.last_seen_at, now, offline_after), "last_seen_at": node.last_seen_at,
            "logins": {lane: {"status": login_badge(logins.get(lane)),
                              "auth_method": (logins.get(lane) or {}).get("auth_method"),
                              "error": (logins.get(lane) or {}).get("error")}
                       for lane in ("claude", "codex")},
            "metrics": {k: (node.metrics or {}).get(k) for k in ("cpu_pct", "mem_used_pct", "disk_free_gb", "gpus")}}


def context(db: Session, task: Task, now: datetime, offline_after: int, limit: int) -> dict:
    project = db.get(Project, task.project_id)
    nodes = db.scalars(select(Node).where(Node.disabled.is_(False))).all()
    eligible = [n for n in nodes if set(project.node_selector or ()) <= set(node_labels(n))]
    names = {n.id: n.name for n in nodes}
    steps = db.scalars(select(Step).where(Step.task_id == task.id).order_by(Step.seq, Step.attempt)).all()
    events = db.scalars(select(Event).where(Event.task_id == task.id).order_by(Event.id.desc()).limit(40)).all()
    approvals = db.scalars(select(Approval).where(Approval.task_id == task.id, Approval.status == "pending")).all()
    fixes = db.scalar(select(func.count()).select_from(Approval).where(
        Approval.task_id == task.id, Approval.kind == "fix", Approval.decided_by.like("agent:%")))
    forms = db.scalars(select(HumanRequest).where(HumanRequest.task_id == task.id,
                                                  HumanRequest.status == "pending")).all()
    decisions = _decisions(db, task)
    return {
        "now": now,
        "project": {"slug": project.slug, "name": project.name, "workdir": project.workdir,
                    "node_selector": project.node_selector, "context": (project.context or "")[:1500]},
        "task": {"id": task.id, "title": task.title, "objective": task.objective[:2000],
                 "success_criteria": task.success_criteria, "status": task.status, "updated_at": task.updated_at,
                 "parent_task_id": task.parent_task_id},
        "steps": [_step_view(s, names) for s in steps],
        "events": [{"at": e.at, "level": e.level, "message": e.message[:400]} for e in reversed(events)],
        "pending_approvals": [{"kind": a.kind, "choice": a.choice} for a in approvals],
        "open_forms": [{"request_id": f.id, "answered_by": f.answered_by, "items": len(f.form.get("items", []))}
                       for f in forms],
        "machines": [_node_view(n, now, offline_after) for n in eligible],
        "quota_used_percent": quota_usage(db, now),
        "previous_operator_decisions": [{"at": d.at, "action": d.action, "status": d.status, "model": d.model,
                                         "diagnosis": d.diagnosis[:400], "human_message": d.human_message}
                                        for d in decisions],
        "limits": {"operator_interventions_used": len(decisions), "operator_limit": limit,
                   "agent_fixes_applied": fixes, "agent_fix_limit": AGENT_FIX_LIMIT},
    }


def _record(db: Session, task: Task, model: str, action: str, status: str, diagnosis: str,
            payload: dict | None = None, human_message: str | None = None,
            not_before: datetime | None = None) -> OperatorDecision:
    row = OperatorDecision(task_id=task.id, model=model, action=action, status=status, diagnosis=diagnosis[:3000],
                           payload=payload or {}, human_message=human_message, not_before=not_before)
    db.add(row)
    return row


def _retire_pending_fix(db: Session, task: Task, now: datetime, who: str) -> None:
    """A fix the researcher never answered is superseded by the operator's own decision."""
    pending = task_service.pending_approval(db, task)
    if pending is not None and pending.kind == "fix":
        pending.status, pending.decided_at, pending.decided_by = "rejected", now, who
        db.add(Event(task_id=task.id, message="대기 중이던 수정 제안은 운영자 판단으로 대체한다"))


def _retry(db: Session, task: Task, result: OperatorResult, now: datetime, who: str) -> str:
    failed = task_service.last_pipeline_step(db, task)
    if failed is None:
        raise ValueError("다시 돌릴 단계가 없다")
    note = ""
    if result.note_for_agent:
        note = f"\n\n## 운영자 메모 ({who})\n{result.diagnosis}\n{result.note_for_agent}"
    if failed.kind == "run" and not note:
        last = db.scalar(select(Step).where(Step.task_id == task.id).order_by(Step.seq.desc()).limit(1))
        db.add(Step(task_id=task.id, seq=last.seq + 1, kind="run", model="none", attempt=1, input=failed.input))
        task.status = "running"
        return "run 단계 다시 실행"
    step = task_service.rerun_failed_step(db, task, failed, now, note, model=result.model)
    return f"{step.kind} 단계 다시 실행 ({step.model})"


def _fix(db: Session, task: Task, result: OperatorResult, now: datetime, who: str) -> tuple[str, str]:
    db.add(Approval(task_id=task.id, kind="fix", status="pending",
                    choice={"cause": result.diagnosis, "fix": result.fix, "confidence": result.confidence,
                            "risk": "", "retry_after_fix": True, "diagnosed_by": who}))
    db.flush()
    if result.confidence == "low":
        return "escalated", "진단 확신이 낮아 수정 제안을 연구자 확인으로 남긴다"
    task_service.apply_fix(db, task, now, decided_by=who)
    return "applied", "수정 제안을 적용해 다시 실행한다"


def apply(db: Session, task: Task, result: OperatorResult, model: str, now: datetime) -> OperatorDecision:
    who = label(model)
    payload = result.model_dump(mode="json")
    _retire_pending_fix(db, task, now, who)
    if result.action == "retry":
        what = _retry(db, task, result, now, who)
        row = _record(db, task, model, "retry", "applied", result.diagnosis, payload, result.human_message)
    elif result.action == "fix":
        status, what = _fix(db, task, result, now, who)
        message = result.human_message or (what if status == "escalated" else None)
        row = _record(db, task, model, "fix", status, result.diagnosis, payload, message)
    elif result.action == "wait":
        until = now + timedelta(minutes=result.wait_minutes)
        what = f"{result.wait_minutes}분 뒤 다시 본다"
        row = _record(db, task, model, "wait", "waiting", result.diagnosis, payload, result.human_message, until)
    else:
        what = "연구자 결정 필요"
        row = _record(db, task, model, "escalate", "escalated", result.diagnosis, payload, result.human_message)
    level = "warn" if row.status == "escalated" else "info"
    db.add(Event(task_id=task.id, level=level,
                 message=f"운영자({model}) 판단: {result.diagnosis[:300]} → {what}"))
    db.commit()
    return row


def is_login_error(error: str) -> bool:
    text = error.lower()
    return any(needle in text for needle in LOGIN_NEEDLES)


def _call_failed(db: Session, task: Task, model: str, error: str) -> OperatorDecision:
    row = _record(db, task, model, "error", "failed", f"운영자 호출 실패: {error}")
    db.add(Event(task_id=task.id, level="warn", message=f"운영자({model}) 호출 실패: {error[:300]}"))
    db.commit()
    return row


def _login_expired(db: Session, task: Task, model: str, error: str) -> None:
    help_text = "허브 머신에서 codex login 이 필요합니다" if model.startswith("codex/") else LOGIN_HELP
    db.add(Event(task_id=task.id, level="warn", message=f"운영자({model}) 호출 불가: {help_text} ({error[:120]})"))
    db.commit()
    raise OperatorLoginExpired(error)


def run_once(db: Session, now: datetime, invoke: Invoke, model: str, state_dir: Path, after: timedelta,
             limit: int, offline_after: int) -> OperatorDecision | None:
    """Look at one stuck task per call: brief the model, carry out what it decided, record it either way."""
    task = due_task(db, now, after, limit, model)
    if task is None:
        return None
    bundle = context(db, task, now, offline_after, limit)
    state_dir.mkdir(parents=True, exist_ok=True)
    result_path = state_dir / f"task-{task.id}-{now.strftime('%Y%m%dT%H%M%S')}.json"
    db.add(Event(task_id=task.id, message=f"운영자({model})가 막힌 원인을 살펴본다"))
    db.commit()
    result, error = invoke(build_operator_prompt(bundle, str(result_path)), str(result_path))
    if error and is_login_error(error):
        _login_expired(db, task, model, error)
    if error or result is None:
        return _call_failed(db, task, model, error or "결과 파일 없음")
    model = str(result.get(MODEL_KEY) or model)
    result = {k: v for k, v in result.items() if k != MODEL_KEY}
    try:
        decision = validate_operator_result(result)
    except ValueError as exc:
        return _call_failed(db, task, model, str(exc))
    try:
        return apply(db, task, decision, model, now)
    except Exception as exc:  # noqa: BLE001 - one bad decision must not stop the operator
        db.rollback()
        log.exception("운영자 조치 적용 실패 (작업 %s)", task.id)
        return _call_failed(db, task, model, f"조치 적용 실패: {exc}")
