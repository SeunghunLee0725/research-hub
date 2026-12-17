"""결과 관문에서는 한 곳에서만 묻는다: 결과 카드의 다음 후보가 디렉터 질문 안에 들어간다."""
import pytest

from hub.db.models import DirectorDecision, Task
from hub.services import director, tasks
from tests.conftest import NOW
from tests.test_director import CARD, CHARTER
from tests.test_director_web import _at_gate, _csrf, client, world  # noqa: F401

PAYLOADS = {"wrap_up": {"summary": "종합 보고"}, "hold": {},
            "ask": {"question": "충돌", "options": ["재측정", "폐기"]},
            "budget": {"question": "예산 초과", "intended": {"action": "continue", "next_option": 0, "new_task": None}}}


def _answer(client, page, row, choice, comment=""):  # noqa: F811
    return client.post(f"/director/{row.id}/answer", follow_redirects=False,
                       data={"csrf": _csrf(page), "choice": choice, "comment": comment})


@pytest.mark.parametrize("action", PAYLOADS)
def test_the_candidates_are_inside_the_one_director_question(client, db, world, action):  # noqa: F811
    director.confirm_charter(db, world, CHARTER, NOW)
    task, row = _at_gate(db, world, action, PAYLOADS[action])
    for url in (f"/tasks/{task.id}", "/projects/drug"):
        page = client.get(url).text
        assert page.count(f'action="/director/{row.id}/answer"') == 1
        assert "/approve-result" not in page
        assert 'value="candidate:1"' in page and "같은 점검 반복" in page
        # 예산 질문의 "디렉터 계획대로"가 이미 후보 0 이면 같은 선택지를 두 번 보이지 않는다
        assert ('value="candidate:0"' in page) is (action != "budget")


@pytest.mark.parametrize("action", PAYLOADS)
def test_choosing_a_candidate_answers_the_question_and_starts_it(client, db, world, action):  # noqa: F811
    director.confirm_charter(db, world, CHARTER, NOW)
    task, row = _at_gate(db, world, action, PAYLOADS[action])
    page = client.get(f"/tasks/{task.id}").text
    resp = _answer(client, page, row, "candidate:1", "짧게")
    follow = db.query(Task).filter_by(parent_task_id=task.id).one()
    assert resp.status_code == 303 and resp.headers["location"] == f"/tasks/{follow.id}"
    for obj in (row, task, world):
        db.refresh(obj)
    assert follow.title == "같은 점검 반복" and task.status == "done" and world.closed_at is None
    assert row.status == "answered" and "같은 점검 반복" in row.answer["text"]
    assert "같은 점검 반복" in "\n".join(director._journal(db, world, 5))  # 다음 디렉터 판단이 이 답을 읽는다


def test_stopping_accepts_the_result_and_keeps_the_project_open(client, db, world):  # noqa: F811
    task, row = _at_gate(db, world, "wrap_up", PAYLOADS["wrap_up"])
    page = client.get(f"/tasks/{task.id}").text
    assert _answer(client, page, row, "candidate:none").headers["location"] == f"/tasks/{task.id}"
    for obj in (row, task, world):
        db.refresh(obj)
    assert (row.status, task.status, world.closed_at) == ("answered", "done", None)
    assert db.query(Task).count() == 1


@pytest.mark.parametrize("choice", ["candidate:9", "candidate:-1", "candidate:x"])
def test_an_unknown_candidate_leaves_the_question_open(client, db, world, choice):  # noqa: F811
    task, row = _at_gate(db, world, "hold", {})
    page = client.get(f"/tasks/{task.id}").text
    assert _answer(client, page, row, choice).status_code == 409
    db.refresh(row), db.refresh(task)
    assert (row.status, task.status) == ("pending", "review")


def test_an_old_result_form_also_settles_the_question(client, db, world):  # noqa: F811
    task, row = _at_gate(db, world, "wrap_up", PAYLOADS["wrap_up"])
    page = client.get(f"/tasks/{task.id}").text
    resp = client.post(f"/tasks/{task.id}/approve-result", data={"csrf": _csrf(page), "option": "0"},
                       follow_redirects=False)
    follow = db.query(Task).filter_by(parent_task_id=task.id).one()
    assert resp.headers["location"] == f"/tasks/{follow.id}"
    db.refresh(row)
    assert row.status == "answered"


def test_while_the_director_decides_the_result_form_is_folded(client, db, world):  # noqa: F811
    task = tasks.create_task(db, world, "판독", "o", None)
    task.status, task.result_card = "review", CARD
    tasks.open_result_approval(db, task)
    db.commit()
    page = client.get(f"/tasks/{task.id}").text
    assert "디렉터가 다음 방향을 정하는 중" in page and "기다리지 않고 직접 정하기" in page
    assert db.query(DirectorDecision).count() == 0


def test_a_charter_draft_question_points_only_to_the_charter(client, db, world):  # noqa: F811
    world.charter = CHARTER
    task, _ = _at_gate(db, world, "charter", {})
    page = client.get(f"/tasks/{task.id}").text
    assert "헌장 초안 확인" in page and "/approve-result" not in page
