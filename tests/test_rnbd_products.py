"""D-1 제품 화면: 제품을 등록하면 게이트 G1~G5 가 생기고, 게이트·트랙 작업·견적·ERP 스냅샷을 한 화면에서 본다."""
import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from hub.db.models import Project, Task
from hub.db.rnbd import ActionApproval, ErpSnapshot, Gate, Product
from hub.db.rnbd_quotes import Quote, QuoteLine
from hub.main import create_app
from hub.services import rnbd_approvals, rnbd_products
from tests.conftest import ADMIN_PASSWORD, NOW


def test_create_product_makes_five_open_gates_with_criteria(db):
    p = rnbd_products.create_product(db, slug="q-lab-pro", name="Q-Lab Pro", summary="실험실 공기질 측정기",
                                     erp_project_id=1)
    gates = db.query(Gate).filter_by(product_id=p.id).order_by(Gate.code).all()
    assert [(g.code, g.status) for g in gates] == [("G1", "open"), ("G2", "open"), ("G3", "open"), ("G4", "open"),
                                                  ("G5", "open")]
    assert "요구사항" in gates[0].criteria and "출시" in gates[4].criteria
    with pytest.raises(rnbd_products.ProductError):
        rnbd_products.create_product(db, slug="q-lab-pro", name="dup", summary=None, erp_project_id=None)
    with pytest.raises(rnbd_products.ProductError):
        rnbd_products.create_product(db, slug="Bad Slug", name="x", summary=None, erp_project_id=None)


def test_only_the_next_gate_can_be_requested_and_summary_names_product(db):
    p = rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=None)
    rnbd_products.save_requirement(db, p, code="R1", title="벤젠", detail=None, acceptance="±20%", priority="must",
                                   status="agreed")
    first = rnbd_products.request_next_gate(db, p, NOW)
    assert first.summary.startswith("Q-Lab Pro G1")
    assert rnbd_products.request_next_gate(db, p, NOW).id == first.id  # 이미 요청 중이면 같은 요청
    rnbd_approvals.decide(db, first.id, approve=True, by="test", now=NOW)
    rnbd_approvals.execute(db, first.id, rnbd_approvals.default_executors(), NOW)
    assert rnbd_products.next_gate(db, p).code == "G2"
    assert "G2" in rnbd_products.request_next_gate(db, p, NOW).summary


def test_link_track_to_existing_project(db):
    p = rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=None)
    db.add(Project(slug="qlab-fw", name="펌웨어", workdir="~/x", node_selector=[]))
    db.commit()
    rnbd_products.link_track(db, p, "fw", "qlab-fw")
    with pytest.raises(rnbd_products.ProductError):
        rnbd_products.link_track(db, p, "fw", "qlab-fw")  # 트랙당 프로젝트 하나
    with pytest.raises(rnbd_products.ProductError):
        rnbd_products.link_track(db, p, "sw", "missing")
    with pytest.raises(rnbd_products.ProductError):
        rnbd_products.link_track(db, p, "nope", "qlab-fw")


@pytest.fixture()
def client(settings):
    with TestClient(create_app(settings)) as c:
        c.post("/login", data={"password": ADMIN_PASSWORD})
        yield c


def _csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def test_pages_need_login(settings, db):
    rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=None)
    with TestClient(create_app(settings)) as anon:
        for path in ("/rnbd/products", "/rnbd/products/qlab"):
            assert anon.get(path, follow_redirects=False).status_code == 303
        assert anon.post("/rnbd/products", data={"csrf": "x", "slug": "a", "name": "a"},
                         follow_redirects=False).status_code == 401


def test_create_from_form_and_overview(client, db):
    csrf = _csrf(client.get("/rnbd/products").text)
    r = client.post("/rnbd/products", data={"csrf": csrf, "slug": "qlab", "name": "Q-Lab Pro", "summary": "측정기",
                                            "erp_project_id": "1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/rnbd/products/qlab"
    p = db.query(Product).filter_by(slug="qlab").one()
    proj = Project(slug="qlab-fw", name="펌웨어", workdir="~/x", node_selector=[])
    db.add(proj)
    db.flush()
    db.add(Task(project_id=proj.id, title="드라이버 작성", objective="x", status="running"))
    q = Quote(gmail_message_id="m1", from_addr="s@v", subject="센서 견적", received_at=NOW, status="extracted",
              supplier_name="벤더", extraction={}, product_id=p.id)
    db.add(q)
    db.flush()
    db.add(QuoteLine(quote_id=q.id, line_no=1, item_name="센서", amount=Decimal("1000"), currency="KRW", source_ref="a"))
    db.add(ErpSnapshot(product_id=p.id, endpoint="/v1/research/projects/1", params={}, response={"title": "과제"},
                       response_sha256="0" * 64, purpose="제품 화면"))
    db.commit()
    rnbd_products.link_track(db, p, "fw", "qlab-fw")
    page = client.get("/rnbd/products/qlab").text
    for text in ("Q-Lab Pro", "G1", "G5", "드라이버 작성", "running", "센서 견적", "1,000", "/v1/research/projects/1",
                 "ERP 과제 1"):
        assert text in page, text
    assert "Q-Lab Pro" in client.get("/rnbd/products").text


def test_request_gate_from_page_creates_pending_approval(client, db):
    p = rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=None)
    rnbd_products.save_requirement(db, p, code="R1", title="벤젠", detail=None, acceptance="±20%", priority="must",
                                   status="agreed")
    csrf = _csrf(client.get("/rnbd/products/qlab").text)
    r = client.post("/rnbd/products/qlab/gates/request", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    approval = db.query(ActionApproval).one()
    assert approval.status == "pending" and approval.payload["gate_id"] == rnbd_products.next_gate(db, p).id
    assert "승인 대기" in client.get("/rnbd/products/qlab").text
    assert client.post("/rnbd/products/qlab/gates/request", data={"csrf": "bad"}).status_code == 403


def test_assign_quote_to_product(client, db):
    rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=None)
    q = Quote(gmail_message_id="m2", from_addr="s@v", subject="견적", received_at=NOW, status="extracted", extraction={})
    db.add(q)
    db.commit()
    page = client.get(f"/rnbd/quotes/{q.id}").text
    assert "Q-Lab Pro" in page
    r = client.post(f"/rnbd/quotes/{q.id}/product", data={"csrf": _csrf(page), "product": "qlab"}, follow_redirects=False)
    assert r.status_code == 303
    db.refresh(q)
    assert q.product_id == db.query(Product).filter_by(slug="qlab").one().id
    client.post(f"/rnbd/quotes/{q.id}/product", data={"csrf": _csrf(page), "product": ""})
    db.refresh(q)
    assert q.product_id is None


def test_erp_refresh_takes_snapshot(client, db, monkeypatch):
    rnbd_products.create_product(db, slug="qlab", name="Q-Lab Pro", summary=None, erp_project_id=1)

    class FakeErp:
        def snapshot(self, db_, path, *, purpose, params=None, product_id=None):
            snap = ErpSnapshot(product_id=product_id, endpoint=path, params={}, response={"title": "과제"},
                               response_sha256="1" * 64, purpose=purpose)
            db_.add(snap)
            db_.commit()
            return snap
    monkeypatch.setattr("hub.web.rnbd_products.erp_client_from", lambda settings: FakeErp())
    csrf = _csrf(client.get("/rnbd/products/qlab").text)
    client.post("/rnbd/products/qlab/erp-refresh", data={"csrf": csrf})
    snap = db.query(ErpSnapshot).one()
    assert snap.endpoint == "/v1/research/projects/1"
