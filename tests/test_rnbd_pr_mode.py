"""D-3 PR 출력 모드: 프로젝트 설정이 단계 임대 정보에 실린다."""
from hub import cli
from hub.db.models import Project, Step, Task
from hub.services import leasing


def test_payload_carries_git_branch_only_in_pr_mode(db, settings):
    project = Project(slug="qlab-fw", name="fw", workdir="~/fw", node_selector=[])
    db.add(project)
    db.flush()
    task = Task(project_id=project.id, title="드라이버 작성", objective="x", status="running")
    db.add(task)
    db.flush()
    step = Step(task_id=task.id, seq=1, kind="plan", model="claude", input={}, status="pending")
    db.add(step)
    db.commit()
    assert "git" not in leasing.step_payload(step, project)
    assert cli.main(["set-output", "qlab-fw", "pr"], settings) == 0
    db.refresh(project)
    assert leasing.step_payload(step, project)["git"] == {"branch": f"rnbd/task-{task.id}",
                                                          "title": f"작업 #{task.id} 드라이버 작성"}
    assert cli.main(["set-output", "qlab-fw", "nope"], settings) == 2
