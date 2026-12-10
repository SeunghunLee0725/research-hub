"""D-3 PR 출력: PR 모드 프로젝트의 작업은 rnbd/task-N 브랜치에서 하고, 보고가 끝나면 커밋·push 하고 초안 PR 을 연다."""
import subprocess

import pytest

from agent.steps import git_output


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "README.md").write_text("hello\n")
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


def test_prepare_switches_to_task_branch_and_is_idempotent(repo):
    git_output.prepare(str(repo), "rnbd/task-7")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "rnbd/task-7"
    (repo / "driver.c").write_text("int x;\n")  # 같은 작업의 다음 단계: 변경이 있어도 그대로 이어서 한다
    git_output.prepare(str(repo), "rnbd/task-7")
    assert (repo / "driver.c").exists()


def test_prepare_refuses_dirty_tree_or_non_repo(repo, tmp_path):
    (repo / "README.md").write_text("changed by someone\n")
    with pytest.raises(git_output.GitOutputError, match="커밋"):
        git_output.prepare(str(repo), "rnbd/task-8")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(git_output.GitOutputError, match="git"):
        git_output.prepare(str(plain), "rnbd/task-8")


def test_publish_commits_pushes_and_opens_draft_pr(repo):
    git_output.prepare(str(repo), "rnbd/task-9")
    (repo / "driver.c").write_text("int x;\n")
    calls = []

    def gh(args, cwd):
        calls.append(args)
        if args[:2] == ["pr", "view"]:
            return 1, ""
        return 0, "https://github.com/o/r/pull/3\n"
    url = git_output.publish(str(repo), "rnbd/task-9", "작업 #9 드라이버", "보고 요약", gh=gh)
    assert url == "https://github.com/o/r/pull/3"
    assert _git(repo, "log", "-1", "--format=%an %s") == "R&BD AI 작업 #9 드라이버"
    assert "rnbd/task-9" in _git(repo, "ls-remote", "--heads", "origin")
    create = calls[-1]
    assert create[:3] == ["pr", "create", "--draft"] and "--head" in create and "rnbd/task-9" in create


def test_publish_reuses_existing_pr_and_skips_empty_commit(repo):
    git_output.prepare(str(repo), "rnbd/task-10")

    def gh(args, cwd):
        assert args[:2] == ["pr", "view"]
        return 0, "https://github.com/o/r/pull/4\n"
    assert git_output.publish(str(repo), "rnbd/task-10", "t", "b", gh=gh) == "https://github.com/o/r/pull/4"
    assert _git(repo, "log", "-1", "--format=%s") == "init"


def test_executor_prepares_branch_before_writing_hub_files(repo, monkeypatch):
    from agent.executor import Executor

    posted = []

    class Client:
        def post(self, path, payload):
            posted.append((path, payload))
            if path == "/agent/v1/lease":
                return {"step": {"id": 1, "task_id": 5, "kind": "run", "model": "claude", "attempt": 1,
                                 "workdir": str(repo), "files": {"research_direction.md": "# 방향"},
                                 "command": "true", "git": {"branch": "rnbd/task-5", "title": "작업 #5 x"}}}
            return {}
    launched = []
    monkeypatch.setattr("agent.executor.run_job.launch", lambda step, state, use_systemd: launched.append(step))
    Executor(Client(), repo.parent / "state", "claude", "m").tick(0.0)
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "rnbd/task-5"
    assert (repo / "research_direction.md").exists() and launched
