import argparse
import getpass
import re
import sys

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from datetime import datetime, timezone

from hub.config import Settings
from hub.db.models import OUTPUT_MODES, PROJECT_KINDS, Node, Project, Step, Task
from hub.db.session import make_sessionmaker
from hub.security import hash_password
from hub.services import nodes, projects, tasks

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _labels(value: str) -> list[str]:
    return [label.strip() for label in value.split(",") if label.strip()]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hub")
    sub = parser.add_subparsers(dest="command", required=True)
    add_node = sub.add_parser("add-node", help="노드를 등록하고 토큰을 한 번 출력")
    add_node.add_argument("name")
    add_node.add_argument("--labels", default="")
    rotate = sub.add_parser("rotate-token", help="노드 토큰 재발급")
    rotate.add_argument("name")
    add_project = sub.add_parser("add-project", help="프로젝트 등록")
    add_project.add_argument("slug")
    add_project.add_argument("name")
    add_project.add_argument("workdir")
    add_project.add_argument("--node-labels", default="")
    add_project.add_argument("--kind", choices=PROJECT_KINDS, default="research", help="research=연구과제, short=단기 프로젝트")
    sub.add_parser("hash-password", help="관리자 비밀번호 해시 생성")
    add_task = sub.add_parser("add-task", help="작업 제안 등록(시작 승인 대기)")
    add_task.add_argument("slug")
    add_task.add_argument("title")
    add_task.add_argument("--objective", required=True)
    add_task.add_argument("--criteria")
    context = sub.add_parser("set-context", help="프로젝트 배경 지시(모든 단계 프롬프트에 포함)를 파일에서 설정")
    context.add_argument("slug")
    context.add_argument("path")
    approve = sub.add_parser("approve-start", help="작업 시작 승인")
    approve.add_argument("task_id", type=int)
    disable = sub.add_parser("disable-node", help="노드에 작업을 배정하지 않는다(실행 중인 단계가 있으면 거부)")
    disable.add_argument("name")
    enable = sub.add_parser("enable-node", help="꺼 둔 노드를 다시 쓴다")
    enable.add_argument("name")
    bom = sub.add_parser("rnbd-bom-import", help="BOM 분석 문서(마크다운)의 제품 표를 작업용 BOM 으로 옮긴다(기존 줄은 바뀜)")
    bom.add_argument("product")
    bom.add_argument("path")
    bom.add_argument("--section", required=True, help="표가 있는 제목에 들어 있는 글자, 예: Q-Lab Pro")
    output = sub.add_parser("set-output", help="작업 결과를 작업 폴더에 바로 쓸지(workdir), 작업 브랜치와 초안 PR 로 낼지(pr)")
    output.add_argument("slug")
    output.add_argument("mode")
    pin = sub.add_parser("pin-project", help="프로젝트를 한 노드에 고정한다")
    pin.add_argument("slug")
    pin.add_argument("node")
    return parser


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "hash-password":
        password = getpass.getpass("새 관리자 비밀번호: ")
        if len(password) < 8:
            print("비밀번호는 8자 이상이어야 합니다.", file=sys.stderr)
            return 2
        print(hash_password(password))
        return 0
    name = (args.slug if args.command in ("add-project", "add-task", "set-context", "pin-project", "set-output")
            else getattr(args, "name", None))
    if name is not None and not NAME_RE.fullmatch(name):
        print(f"이름 형식이 잘못됐습니다(소문자·숫자·하이픈): {name}", file=sys.stderr)
        return 2
    settings = settings or Settings()
    with make_sessionmaker(settings.database_url)() as db:
        try:
            return _run(db, args)
        except IntegrityError:
            db.rollback()
            print(f"이미 존재합니다: {name}", file=sys.stderr)
            return 1


def _run(db, args) -> int:
    if args.command == "add-node":
        _, token = nodes.create_node(db, args.name, _labels(args.labels))
        print("노드 토큰(다시 표시되지 않습니다):")
        print(token)
        return 0
    if args.command == "rotate-token":
        node = db.scalar(select(Node).where(Node.name == args.name))
        if node is None:
            print(f"노드가 없습니다: {args.name}", file=sys.stderr)
            return 1
        print("새 노드 토큰(다시 표시되지 않습니다):")
        print(nodes.rotate_token(db, node))
        return 0
    if args.command == "add-task":
        return _add_task(db, args)
    if args.command == "approve-start":
        return _approve_start(db, args.task_id)
    if args.command == "set-context":
        return _set_context(db, args.slug, args.path)
    if args.command in ("disable-node", "enable-node"):
        return _set_node_disabled(db, args.name, args.command == "disable-node")
    if args.command == "set-output":
        return _set_output(db, args.slug, args.mode)
    if args.command == "rnbd-bom-import":
        return _rnbd_bom_import(db, args)
    if args.command == "pin-project":
        return _pin_project(db, args.slug, args.node)
    projects.create_project(db, args.slug, args.name, args.workdir, _labels(args.node_labels), args.kind)
    print(f"프로젝트 등록: {args.slug}")
    return 0


def _set_node_disabled(db, name: str, disabled: bool) -> int:
    node = db.scalar(select(Node).where(Node.name == name))
    if node is None:
        print(f"노드가 없습니다: {name}", file=sys.stderr)
        return 1
    busy = db.scalar(select(Step.id).where(Step.node_id == node.id, Step.status.in_(("leased", "running"))).limit(1))
    if disabled and busy is not None:
        print(f"{name} 에서 실행 중인 단계가 있습니다(#{busy}). 끝난 뒤 다시 실행하세요.", file=sys.stderr)
        return 1
    node.disabled = disabled
    db.commit()
    print(f"노드 {'끔' if disabled else '켬'}: {name}")
    return 0


def _pin_project(db, slug: str, node_name: str) -> int:
    project = db.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        print(f"프로젝트가 없습니다: {slug}", file=sys.stderr)
        return 1
    if db.scalar(select(Node).where(Node.name == node_name, Node.disabled.is_(False))) is None:
        print(f"쓸 수 있는 노드가 아닙니다: {node_name}", file=sys.stderr)
        return 1
    project.node_selector = [f"node:{node_name}"]
    db.commit()
    print(f"{slug} → {node_name}")
    return 0


def _add_task(db, args) -> int:
    project = db.scalar(select(Project).where(Project.slug == args.slug))
    if project is None:
        print(f"프로젝트가 없습니다: {args.slug}", file=sys.stderr)
        return 1
    try:
        task = tasks.create_task(db, project, args.title, args.objective, args.criteria)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except IntegrityError:
        db.rollback()
        print("이 프로젝트에는 이미 진행 중인 작업이 있습니다(프로젝트당 1개).", file=sys.stderr)
        return 1
    print(f"작업 #{task.id} 등록 — 시작 승인 대기")
    return 0


def _approve_start(db, task_id: int) -> int:
    task = db.get(Task, task_id)
    try:
        if task is None:
            raise ValueError(f"작업이 없습니다: {task_id}")
        tasks.approve_start(db, task, datetime.now(timezone.utc))
    except ValueError as exc:
        db.rollback()
        print(str(exc), file=sys.stderr)
        return 1
    print(f"작업 #{task_id} 시작 승인")
    return 0



def _set_context(db, slug: str, path: str) -> int:
    project = db.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        print(f"프로젝트가 없습니다: {slug}", file=sys.stderr)
        return 1
    try:
        text = open(path, encoding="utf-8").read()
    except OSError as exc:
        print(f"파일을 읽을 수 없습니다: {exc}", file=sys.stderr)
        return 1
    project.context = text[:20000]
    db.commit()
    print(f"배경 지시 설정: {slug} ({len(project.context)}자)")
    return 0


def _set_output(db, slug: str, mode: str) -> int:
    if mode not in OUTPUT_MODES:
        print(f"출력 방식은 {', '.join(OUTPUT_MODES)} 중 하나입니다", file=sys.stderr)
        return 2
    project = db.scalar(select(Project).where(Project.slug == slug))
    if project is None:
        print(f"프로젝트가 없습니다: {slug}", file=sys.stderr)
        return 1
    project.output_mode = mode
    db.commit()
    print(f"출력 방식: {slug} → {mode}")
    return 0


def _rnbd_bom_import(db, args) -> int:
    from pathlib import Path

    from hub.db.rnbd import Product
    from hub.services import rnbd_bom
    product = db.scalar(select(Product).where(Product.slug == args.product))
    if product is None:
        print(f"제품이 없습니다: {args.product}", file=sys.stderr)
        return 1
    try:
        parsed = rnbd_bom.parse_markdown(Path(args.path).read_text(encoding="utf-8"), args.section)
    except (OSError, rnbd_bom.BomError) as exc:
        print(f"BOM 을 읽지 못했습니다: {exc}", file=sys.stderr)
        return 1
    count = rnbd_bom.import_rows(db, product, parsed.rows, source=Path(args.path).name)
    print(f"작업용 BOM {count}줄을 넣었습니다: {product.slug}")
    if parsed.skipped:
        print(f"부품이 아니라 건너뜀: {', '.join(parsed.skipped)}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
