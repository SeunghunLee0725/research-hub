import pytest
from fastapi.testclient import TestClient

from hub.db.models import Project
from hub.main import create_app
from hub.services import leasing, scheduler, tasks
from hub.services.nodes import create_node
from hub.services.pipeline import validate_result
from hub.services.prompts import SCHEMAS, build_prompt
from hub.web.formatting import text_lines
from tests.conftest import ADMIN_PASSWORD, NOW

LONG = ("M3 실측 코드를 bench/에 구현했다. (1) 문항 36개를 만들었다. 정답 일치 0.90을 확인했다. "
        "(2) 계획과 달라진 점: ollama를 따로 두었다.\n(3) 스모크 시험을 했다.")
BRIEF = ["모델 7개의 수학 실력을 잴 준비를 마쳤다.", "문제 36개를 만들고 정답을 기계로 확인했다.", "본 측정은 4~7시간 걸린다."]
PLAN = {"summary": LONG, "brief": BRIEF, "approach": ["0. 경계 확인", "1. 환경 준비"], "needs_implement": True,
        "run": None}


def test_text_lines_breaks_sentences_and_numbered_parts():
    assert text_lines(LONG) == [
        "M3 실측 코드를 bench/에 구현했다.",
        "(1) 문항 36개를 만들었다.",
        "정답 일치 0.90을 확인했다.",
        "(2) 계획과 달라진 점: ollama를 따로 두었다.",
        "(3) 스모크 시험을 했다.",
    ]
    assert text_lines(None) == [] and text_lines("  ") == []
    assert text_lines("v0.40.19 버전") == ["v0.40.19 버전"]


def test_brief_is_optional_and_capped_at_three_lines():
    assert validate_result("plan", {**PLAN, "brief": None})["brief"] is None
    assert "brief" not in {k for k, v in validate_result("implement", {"summary": "s"}).items() if v}
    assert validate_result("implement", {"summary": "s", "brief": BRIEF + ["넷째 줄"]})["brief"] == BRIEF
    assert validate_result("plan", {**PLAN, "brief": ["", " 쉬운 말 "]})["brief"] == ["쉬운 말"]


def test_plan_and_implement_prompts_ask_for_a_plain_three_line_brief():
    assert '"brief"' in SCHEMAS["plan"] and '"brief"' in SCHEMAS["implement"]
    project = Project(slug="p", name="p", workdir="/w")
    prompt = build_prompt("plan", project, tasks_stub(), {}, "/r.json")
    assert "3줄" in prompt and "전문 용어" in prompt


def tasks_stub():
    from hub.db.models import Task
    return Task(title="t", objective="o", success_criteria=None)


@pytest.fixture()
def running(settings, db):
    node, _ = create_node(db, "spark-dbb1", ["claude", "codex"])
    project = Project(slug="kg", name="KG", workdir="/w", node_selector=["node:spark-dbb1"])
    db.add(project)
    db.commit()
    task = tasks.create_task(db, project, "M3 실측", "o", None)
    tasks.approve_start(db, task, NOW)
    scheduler.tick(db, NOW)
    step = leasing.lease_step(db, node, NOW)
    leasing.complete_step(db, step, node, "succeeded", PLAN, None, NOW)
    scheduler.tick(db, NOW)
    with TestClient(create_app(settings)) as client:
        client.post("/login", data={"password": ADMIN_PASSWORD})
        yield client, task


def test_task_page_shows_brief_then_line_broken_details(running):
    client, task = running
    page = client.get(f"/tasks/{task.id}").text
    assert '<div class="brief">' in page
    assert page.index(BRIEF[0]) < page.index("(1) 문항 36개를 만들었다.")
    assert "<li>(1) 문항 36개를 만들었다.</li>" in page
    assert "<li>정답 일치 0.90을 확인했다.</li>" in page
    assert "<li>0. 경계 확인</li>" in page
