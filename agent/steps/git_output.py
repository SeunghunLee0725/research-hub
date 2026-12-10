"""PR 출력(D-3): 작업은 작업 폴더를 바로 고치지 않고 작업 브랜치에서 하고, 끝나면 초안 PR 로 낸다.

브랜치를 바꾸기 전에 커밋 안 된 변경이 있으면 멈춘다. 사람이 하던 일을 섞거나 덮지 않기 위해서다.
"""
import subprocess
from collections.abc import Callable

AUTHOR = ("-c", "user.name=R&BD AI", "-c", "user.email=rnbd-ai@noreply.q-solutions.net")
Gh = Callable[[list[str], str], tuple[int, str]]


class GitOutputError(RuntimeError):
    pass


def _git(workdir: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", workdir, *args], capture_output=True, text=True, timeout=300)
    if check and proc.returncode != 0:
        raise GitOutputError(f"git {args[0]} 실패: {(proc.stderr or proc.stdout).strip()[:300]}")
    return proc


def _gh(args: list[str], cwd: str) -> tuple[int, str]:
    proc = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    return proc.returncode, proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)


def prepare(workdir: str, branch: str) -> None:
    if _git(workdir, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        raise GitOutputError("PR 출력 모드인데 작업 폴더가 git 저장소가 아닙니다")
    current = _git(workdir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current == branch:
        return
    if _git(workdir, "status", "--porcelain").stdout.strip():
        raise GitOutputError(f"작업 폴더({current})에 커밋 안 된 변경이 있어 {branch} 로 바꾸지 않습니다")
    exists = _git(workdir, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
    _git(workdir, "switch", *(() if exists else ("-c",)), branch)


def publish(workdir: str, branch: str, title: str, body: str, gh: Gh = _gh) -> str:
    """변경을 커밋하고 push 한 뒤 초안 PR 주소를 돌려준다. 이미 PR 이 있으면 그 주소."""
    _git(workdir, "add", "-A")
    if _git(workdir, "diff", "--cached", "--quiet", check=False).returncode != 0:
        _git(workdir, *AUTHOR, "commit", "-q", "-m", title)
    _git(workdir, "push", "-q", "-u", "origin", branch)
    code, out = gh(["pr", "view", branch, "--json", "url", "--jq", ".url"], workdir)
    if code == 0 and out.strip():
        return out.strip()
    code, out = gh(["pr", "create", "--draft", "--head", branch, "--title", title, "--body", body], workdir)
    if code != 0:
        raise GitOutputError(f"PR 을 열지 못했습니다: {out.strip()[:300]}")
    return out.strip().splitlines()[-1]
