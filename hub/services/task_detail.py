from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from hub.db.models import Approval, Event, HumanRequest, Media, Node, Project, Step, Task
from hub.services import director, human

STEP_LABELS = {"plan": "계획", "implement": "구현", "run": "실행", "review": "LLM 판정", "analyze": "분석", "verify": "검증", "report": "보고",
               "approve": "승인 판정", "diagnose": "진단", "charter": "헌장 초안", "direct": "방향 판단"}


@dataclass(frozen=True)
class TaskDetail:
    task: Task
    project: Project
    node: str | None
    steps: tuple[Step, ...]
    events: tuple[Event, ...]
    request: HumanRequest | None = None
    media: dict | None = None
    reopenable: bool = False
    fix: Approval | None = None
    decision: object | None = None  # DirectorDecision waiting for the researcher
    candidates: tuple[dict, ...] = ()
    director_deciding: bool = False


def load(db: Session, task_id: int, event_limit: int = 100) -> TaskDetail | None:
    task = db.get(Task, task_id)
    if task is None:
        return None
    node = db.get(Node, task.node_id) if task.node_id else None
    steps = db.scalars(select(Step).where(Step.task_id == task_id).order_by(Step.seq, Step.attempt)).all()
    events = db.scalars(select(Event).where(Event.task_id == task_id)
                        .order_by(Event.id.desc()).limit(event_limit)).all()
    request = human.open_request(db, task)
    media = dict(db.execute(select(Media.path, Media.id).where(Media.step_id == request.step_id)).all()) if request else {}
    reopenable = task.status == "problem" and (request or human.last_submitted(db, task)) is not None
    fix = db.scalar(select(Approval).where(Approval.task_id == task_id, Approval.kind == "fix",
                                           Approval.status == "pending"))
    project = db.get(Project, task.project_id)
    decision = director.pending_decision(db, task)
    return TaskDetail(task, project, node.name if node else None,
                      tuple(steps), tuple(events), request, media, reopenable, fix,
                      decision, tuple(director.candidates(db, decision)) if decision else (),
                      task.status == "review" and decision is None and director.is_active(project))
