"""D-2 제품 모드: 게이트를 지나야 트랙 작업이 열리고, PRD·요구사항이 G1 의 근거가 되며, 게이트를 지나면 열린 트랙에 착수 작업을 제안한다."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from hub.db.models import Project, Task
from hub.db.rnbd import Gate, Requirement
from hub.main import create_app
from hub.services import rnbd_approvals, rnbd_gating, rnbd_prd, rnbd_products, tasks
from tests.conftest import ADMIN_PASSWORD, NOW


@pytest.fixture()
def product(db):
    p = rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary="실험실 측정기", erp_project_id=None)
    for slug in ("qlab-design", "qlab-fw", "qlab-test"):
        db.add(Project(slug=slug, name=slug, workdir=f"~/{slug}", node_selector=[]))
    db.commit()
    rnbd_products.link_track(db, p, "design", "qlab-design")
    rnbd_products.link_track(db, p, "fw", "qlab-fw")
    rnbd_products.link_track(db, p, "test", "qlab-test")
    return p


def _project(db, slug):
    return db.query(Project).filter_by(slug=slug).one()


def _pass(db, product, code):
    gate = db.query(Gate).filter_by(product_id=product.id, code=code).one()
    a = rnbd_approvals.request_gate_pass(db, gate.id, NOW)
    rnbd_approvals.decide(db, a.id, approve=True, by="t", now=NOW)
    rnbd_approvals.execute(db, a.id, rnbd_approvals.default_executors(), NOW)


def _agree(db, product):
    rnbd_products.save_requirement(db, product, code="R1", title="벤젠 1 ppm 측정", detail=None,
                                   acceptance="표준가스 1 ppm 에서 오차 ±20% 이내", priority="must", status="agreed")


def test_tracks_wait_for_their_gate(db, product):
    fw = _project(db, "qlab-fw")
    assert "G2" in rnbd_gating.blocked_reason(db, fw.id)
    with pytest.raises(ValueError, match="G2"):
        tasks.create_task(db, fw, "드라이버", "x", None)
    assert rnbd_gating.blocked_reason(db, db.query(Project).filter_by(slug="qlab-design").one().id) is not None
    assert rnbd_gating.blocked_reason(db, 999999) is None  # 제품에 안 붙은 프로젝트는 상관없다
    _agree(db, product)
    _pass(db, product, "G1")
    assert rnbd_gating.blocked_reason(db, _project(db, "qlab-design").id) is None
    assert rnbd_gating.blocked_reason(db, fw.id) is not None


def test_approve_start_is_blocked_too(db, product):
    fw = _project(db, "qlab-fw")
    task = Task(project_id=fw.id, title="몰래 만든 작업", objective="x", status="proposed")
    db.add(task)
    db.commit()
    with pytest.raises(ValueError, match="G2"):
        tasks.approve_start(db, task, NOW)
    db.refresh(task)
    assert task.status == "proposed"


def test_g1_needs_agreed_requirements_with_acceptance(db, product):
    with pytest.raises(rnbd_products.ProductError, match="요구사항"):
        rnbd_products.request_next_gate(db, product, NOW)
    rnbd_products.save_requirement(db, product, code="R1", title="벤젠", detail=None, acceptance=None,
                                   priority="must", status="agreed")
    with pytest.raises(rnbd_products.ProductError, match="합격 기준"):
        rnbd_products.request_next_gate(db, product, NOW)
    _agree(db, product)  # 같은 코드면 고친다
    assert db.query(Requirement).filter_by(product_id=product.id).count() == 1
    assert rnbd_products.request_next_gate(db, product, NOW).status == "pending"


def test_passing_a_gate_proposes_kickoff_in_unlocked_tracks(db, product):
    _agree(db, product)
    _pass(db, product, "G1")
    design = db.query(Task).filter_by(project_id=_project(db, "qlab-design").id).one()
    assert design.status == "proposed" and "G1" in design.title and "벤젠 1 ppm" in design.objective
    assert db.query(Task).filter_by(project_id=_project(db, "qlab-fw").id).count() == 0
    _pass(db, product, "G2")
    assert db.query(Task).filter_by(project_id=_project(db, "qlab-fw").id).count() == 1
    assert db.query(Task).filter_by(project_id=_project(db, "qlab-design").id).count() == 1  # 진행 중이면 더 만들지 않는다


def test_prd_draft_applies_answer_and_keeps_agreed_requirements(db, product):
    _agree(db, product)
    rnbd_products.save_requirement(db, product, code="R9", title="옛 초안", detail=None, acceptance=None,
                                   priority="could", status="draft")
    rnbd_products.add_source(db, product, "bom.md", "# BOM\nPID-AH2 405,000원")
    rnbd_products.request_prd(db, product)
    seen = {}

    def invoke(prompt, workdir):
        from pathlib import Path
        seen["files"] = sorted(p.name for p in Path(workdir).iterdir())
        seen["prompt"] = prompt
        return {"prd": "# Q-Lab Pro PRD\n실험실용", "requirements": [
            {"code": "R1", "title": "덮어쓰면 안 됨", "acceptance": "x", "priority": "must"},
            {"code": "R2", "title": "HCHO 0.1 ppm 분해능", "detail": "SFA30", "acceptance": "0.1 ppm 단계 응답",
             "priority": "must"}]}, None
    assert rnbd_prd.draft_pending(db, invoke, NOW) == 1
    db.refresh(product)
    assert product.prd.startswith("# Q-Lab Pro PRD") and product.prd_status == "drafted"
    assert "bom.md" in seen["files"] and "product.md" in seen["files"]
    assert "지시" in seen["prompt"]
    reqs = {r.code: r for r in db.query(Requirement).filter_by(product_id=product.id)}
    assert reqs["R1"].title == "벤젠 1 ppm 측정" and reqs["R1"].status == "agreed"
    assert reqs["R2"].status == "draft" and "R9" not in reqs
    assert rnbd_prd.draft_pending(db, invoke, NOW) == 0


def test_prd_draft_failure_is_recorded(db, product):
    rnbd_products.request_prd(db, product)
    assert rnbd_prd.draft_pending(db, lambda p, w: (None, "시간 초과"), NOW) == 0
    db.refresh(product)
    assert product.prd_status == "failed" and "시간 초과" in product.prd_error
    rnbd_products.request_prd(db, product)
    assert rnbd_prd.draft_pending(db, lambda p, w: ({"prd": "x", "requirements": [{"code": "bad code!",
                                                     "title": "t", "priority": "must"}]}, None), NOW) == 0
    db.refresh(product)
    assert product.prd_status == "failed"


def _csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def test_product_page_edits_requirements_sources_and_prd(db, settings, product):
    with TestClient(create_app(settings)) as c:
        c.post("/login", data={"password": ADMIN_PASSWORD})
        csrf = _csrf(c.get("/rnbd/products/qlab").text)
        c.post("/rnbd/products/qlab/requirements", data={"csrf": csrf, "code": "R1", "title": "벤젠 측정",
                                                         "acceptance": "±20%", "priority": "must", "status": "agreed"})
        c.post("/rnbd/products/qlab/sources", data={"csrf": csrf}, files={"file": ("bom.md", "# BOM".encode())})
        r = c.post("/rnbd/products/qlab/prd", data={"csrf": csrf}, follow_redirects=False)
        assert r.status_code == 303
        page = c.get("/rnbd/products/qlab").text
        assert c.post("/rnbd/products/qlab/sources", data={"csrf": csrf},
                      files={"file": ("x.bin", b"\x00\xff" * 10)}).status_code == 422
    db.refresh(product)
    assert product.prd_status == "requested" and "bom.md" in product.prd_sources
    assert "벤젠 측정" in page and "bom.md" in page and "초안 작성 대기" in page
    assert json.dumps(product.prd_sources, ensure_ascii=False).count("# BOM") == 1
