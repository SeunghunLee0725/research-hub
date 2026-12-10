"""D-1 제품: 등록하면 게이트 G1~G5 가 열린 채로 생기고, 게이트는 순서대로 하나씩 사람의 승인으로 지난다."""
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hub.db.models import Project, Task
from hub.db.rnbd import GATE_CODES, REQUIREMENT_PRIORITIES, REQUIREMENT_STATUSES, TRACKS, ActionApproval, ErpSnapshot, \
    Gate, Product, ProductTrack, Requirement, WorkBomLine
from hub.db.rnbd_quotes import Quote
from hub.services import rnbd_approvals, rnbd_gating, tasks

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
GATE_CRITERIA = {
    "G1": "요구사항 승인: 측정 가능한 요구사항과 테스트 합격 기준이 정해졌다",
    "G2": "설계 동결: 작업용 BOM·회로가 확정되고 단종·리드타임을 확인했다",
    "G3": "공급사·예산 확정: 품목별 견적을 비교해 공급사와 금액을 정했다",
    "G4": "검수 확인: 입고품을 합격 기준으로 검수하고 ERP 에 검수 서명했다",
    "G5": "출시 판정: 테스트 보고서로 합격 기준 충족을 확인했다",
}
TRACK_LABELS = rnbd_gating.TRACK_LABELS
log = logging.getLogger(__name__)
REQ_CODE_RE = re.compile(r"^[A-Z][A-Z0-9-]{0,15}$")
MAX_SOURCE_CHARS, MAX_SOURCES = 200_000, 20


class ProductError(ValueError):
    pass


@dataclass(frozen=True)
class TrackView:
    track: str
    project: Project
    task: Task | None


@dataclass(frozen=True)
class Overview:
    product: Product
    gates: list[Gate]
    pending: dict[int, ActionApproval]
    tracks: list[TrackView]
    requirements: list[Requirement]
    bom: list[WorkBomLine]
    quotes: list[Quote]
    snapshots: list[ErpSnapshot]


def create_product(db: Session, *, slug: str, name: str, summary: str | None, erp_project_id: int | None) -> Product:
    if not SLUG_RE.fullmatch(slug):
        raise ProductError("제품 ID는 영문 소문자·숫자·하이픈만 쓸 수 있습니다")
    product = Product(slug=slug, name=name.strip() or slug, summary=(summary or "").strip() or None,
                      erp_project_id=erp_project_id)
    db.add(product)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ProductError("같은 ID의 제품이 이미 있습니다") from exc
    db.add_all(Gate(product_id=product.id, code=code, criteria=GATE_CRITERIA[code]) for code in GATE_CODES)
    db.commit()
    return product


def gates(db: Session, product: Product) -> list[Gate]:
    return list(db.scalars(select(Gate).where(Gate.product_id == product.id).order_by(Gate.code)))


def next_gate(db: Session, product: Product) -> Gate | None:
    return next((g for g in gates(db, product) if g.status == "open"), None)


def request_next_gate(db: Session, product: Product, now: datetime) -> ActionApproval:
    gate = next_gate(db, product)
    if gate is None:
        raise ProductError("모든 게이트를 통과했습니다")
    if gate.code == "G1":
        _ensure_g1_ready(db, product)
    return rnbd_approvals.request(db, "gate_pass", f"gate:{gate.id}", {"gate_id": gate.id},
                                  f"{product.name} {gate.code} 통과 — {gate.criteria}", now)


def link_track(db: Session, product: Product, track: str, project_slug: str) -> ProductTrack:
    if track not in TRACKS:
        raise ProductError("알 수 없는 트랙입니다")
    project = db.scalar(select(Project).where(Project.slug == project_slug))
    if project is None:
        raise ProductError("그런 Hub 프로젝트가 없습니다")
    link = ProductTrack(product_id=product.id, track=track, project_id=project.id)
    db.add(link)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ProductError("이 트랙이나 프로젝트는 이미 연결되어 있습니다") from exc
    return link


def _pending(db: Session, gate_list: list[Gate]) -> dict[int, ActionApproval]:
    keys = {f"gate:{g.id}": g.id for g in gate_list}
    rows = db.scalars(select(ActionApproval).where(ActionApproval.dedup_key.in_(keys),
                                                   ActionApproval.status.in_(("pending", "approved"))))
    return {keys[a.dedup_key]: a for a in rows}


def _tracks(db: Session, product: Product) -> list[TrackView]:
    rows = db.execute(select(ProductTrack.track, Project).join(Project, Project.id == ProductTrack.project_id)
                      .where(ProductTrack.product_id == product.id)).all()
    out = []
    for track, project in sorted(rows, key=lambda r: TRACKS.index(r[0])):
        task = db.scalar(select(Task).where(Task.project_id == project.id).order_by(Task.created_at.desc(),
                                                                                  Task.id.desc()).limit(1))
        out.append(TrackView(track, project, task))
    return out


def overview(db: Session, product: Product) -> Overview:
    gate_list = gates(db, product)
    by_product = lambda model, *order: list(db.scalars(  # noqa: E731
        select(model).where(model.product_id == product.id).order_by(*order)))
    return Overview(
        product=product, gates=gate_list, pending=_pending(db, gate_list), tracks=_tracks(db, product),
        requirements=by_product(Requirement, Requirement.code), bom=by_product(WorkBomLine, WorkBomLine.line_no),
        quotes=by_product(Quote, Quote.received_at.desc()),
        snapshots=list(db.scalars(select(ErpSnapshot).where(ErpSnapshot.product_id == product.id)
                                  .order_by(ErpSnapshot.fetched_at.desc()).limit(10))))


def _ensure_g1_ready(db: Session, product: Product) -> None:
    agreed = list(db.scalars(select(Requirement).where(Requirement.product_id == product.id,
                                                       Requirement.status == "agreed")))
    if not agreed:
        raise ProductError("G1 을 요청하려면 합의된(agreed) 요구사항이 하나 이상 있어야 합니다")
    missing = [r.code for r in agreed if r.priority == "must" and not (r.acceptance or "").strip()]
    if missing:
        raise ProductError(f"합격 기준이 없는 필수 요구사항이 있습니다: {', '.join(missing)}")


def save_requirement(db: Session, product: Product, *, code: str, title: str, detail: str | None,
                     acceptance: str | None, priority: str, status: str) -> Requirement:
    """같은 코드가 있으면 고치고, 없으면 만든다."""
    code = code.strip().upper()
    if not REQ_CODE_RE.fullmatch(code):
        raise ProductError("요구사항 코드는 R1, SAFE-2 처럼 영문 대문자로 시작해야 합니다")
    if priority not in REQUIREMENT_PRIORITIES or status not in REQUIREMENT_STATUSES:
        raise ProductError("우선순위나 상태가 올바르지 않습니다")
    if not title.strip():
        raise ProductError("요구사항 제목이 비어 있습니다")
    row = db.scalar(select(Requirement).where(Requirement.product_id == product.id, Requirement.code == code))
    if row is None:
        row = Requirement(product_id=product.id, code=code)
        db.add(row)
    row.title, row.priority, row.status = title.strip()[:200], priority, status
    row.detail = (detail or "").strip() or None
    row.acceptance = (acceptance or "").strip() or None
    db.commit()
    return row


def add_source(db: Session, product: Product, name: str, body: str) -> None:
    if len(body) > MAX_SOURCE_CHARS:
        raise ProductError(f"자료가 너무 깁니다({MAX_SOURCE_CHARS:,}자 이하)")
    sources = dict(product.prd_sources or {})
    if name not in sources and len(sources) >= MAX_SOURCES:
        raise ProductError(f"자료는 {MAX_SOURCES}개까지 넣을 수 있습니다")
    product.prd_sources = {**sources, name: body}
    db.commit()


def request_prd(db: Session, product: Product) -> None:
    product.prd_status, product.prd_error = "requested", None
    db.commit()


def _kickoff_objective(db: Session, product: Product, gate_code: str, track: str) -> str:
    reqs = db.scalars(select(Requirement).where(Requirement.product_id == product.id, Requirement.status == "agreed")
                      .order_by(Requirement.code))
    lines = "\n".join(f"- {r.code} {r.title}" + (f" (합격 기준: {r.acceptance})" if r.acceptance else "")
                       for r in reqs)
    return (f"{product.name} 의 {gate_code} 게이트를 통과해 {TRACK_LABELS[track]} 트랙을 시작한다.\n\n"
            f"## 제품\n{product.summary or ''}\n\n## 합의된 요구사항\n{lines or '(없음)'}\n\n"
            f"## PRD\n{(product.prd or '(없음)')[:4000]}\n\n"
            "먼저 이 트랙에서 할 일을 나누고 첫 산출물을 만든다. 요구사항의 합격 기준을 벗어나는 결정은 하지 않는다.")[:8000]


def propose_unlocked(db: Session, product: Product, gate_code: str) -> list[int]:
    """방금 지난 게이트로 열린 트랙마다 착수 작업을 제안한다. 진행 중 작업이 있는 트랙은 건너뛴다."""
    rows = db.execute(select(ProductTrack.track, Project).join(Project, Project.id == ProductTrack.project_id)
                      .where(ProductTrack.product_id == product.id)).all()
    made = []
    for track, project in rows:
        if rnbd_gating.TRACK_REQUIRES[track] != gate_code or project.closed_at is not None:
            continue
        active = db.scalar(select(Task.id).where(Task.project_id == project.id,
                                                 Task.status.notin_(("done", "cancelled"))).limit(1))
        if active is not None:
            continue
        try:
            task = tasks.create_task(db, project, f"{gate_code} 통과: {TRACK_LABELS[track]} 트랙 착수",
                                     _kickoff_objective(db, product, gate_code, track), None)
        except ValueError:  # 게이트 통과는 이미 정해졌다. 제안 하나가 안 돼도 승인을 되돌리지 않는다
            log.exception("%s %s 트랙 착수 작업을 제안하지 못했습니다", product.slug, track)
            continue
        made.append(task.id)
    return made
