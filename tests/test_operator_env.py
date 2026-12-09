"""운영자가 부르는 모델은 작업 기록(남이 쓴 글)을 읽고 Bash 를 쓴다. 허브의 비밀값(HUB_*)은 그 프로세스에 넘기지 않는다."""
import json
import subprocess
from pathlib import Path

from hub import operator_worker
from hub.config import Settings

SECRETS = {"HUB_DATABASE_URL": "postgresql://u:pw@h/db", "HUB_SESSION_SECRET": "s",
           "HUB_TELEGRAM_BOT_TOKEN": "t", "HUB_OPERATOR_OAUTH_TOKEN": "o", "HUB_BOARD_TOKEN_HASH": "b",
           "HUB_ERP_TOKEN": "erpk_secret"}


def _with_secrets(monkeypatch):
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", "/home/x")


def test_claude_environment_has_no_hub_secrets(monkeypatch):
    _with_secrets(monkeypatch)
    env = operator_worker._environment("tok")
    assert not [k for k in env if k.startswith("HUB_")]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/x"


def test_claude_environment_without_token_keeps_the_machine_login(monkeypatch):
    _with_secrets(monkeypatch)
    env = operator_worker._environment(None)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert not [k for k in env if k.startswith("HUB_")]


def test_codex_fallback_gets_no_hub_secrets(monkeypatch, tmp_path):
    _with_secrets(monkeypatch)
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs.get("env") or {"<inherited>": "yes"})
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(operator_worker.subprocess, "run", fake_run)
    settings = Settings(database_url="x", session_secret="x", admin_password_hash="x",
                        operator_state_dir=str(tmp_path), operator_codex_bin="/bin/codex")
    operator_worker.codex_invoker(settings, Path("/home/x"))("prompt", str(tmp_path / "r.json"))
    assert "<inherited>" not in seen
    assert not [k for k in seen if k.startswith("HUB_")]


# 운영자 모델은 조사만 한다: 셸·쓰기 도구 없이 읽기만 하고, 답은 마지막 메시지의 JSON 으로 받는다.
def test_claude_operator_can_only_read():
    cmd = operator_worker.build_command("/c", "m")
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert sorted(allowed) == ["Glob", "Grep", "Read"]
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert {"Bash", "Write", "Edit", "WebFetch", "WebSearch"} <= set(denied)
    assert "acceptEdits" not in cmd


def _fake_claude(monkeypatch, stdout, rc=0):
    monkeypatch.setattr(operator_worker.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, rc, stdout, ""))


def test_claude_answer_is_read_from_the_final_message_and_saved(monkeypatch, tmp_path):
    answer = '판단은 이렇다.\n```json\n{"action": "retry", "diagnosis": "로그인 만료"}\n```'
    _fake_claude(monkeypatch, json.dumps({"is_error": False, "result": answer}))
    settings = Settings(database_url="x", session_secret="x", admin_password_hash="x", operator_claude_bin="/c")
    path = tmp_path / "r.json"
    result, error = operator_worker.invoker(settings, Path("/h"))("p", str(path))
    assert error is None and result == {"action": "retry", "diagnosis": "로그인 만료"}
    assert json.loads(path.read_text()) == result


def test_claude_answer_without_json_is_an_error(monkeypatch, tmp_path):
    _fake_claude(monkeypatch, '{"is_error": false, "result": "모르겠다"}')
    settings = Settings(database_url="x", session_secret="x", admin_password_hash="x", operator_claude_bin="/c")
    result, error = operator_worker.invoker(settings, Path("/h"))("p", str(tmp_path / "r.json"))
    assert result is None and error


def test_codex_fallback_is_off_unless_enabled(monkeypatch):
    base = {"database_url": "x", "session_secret": "x", "admin_password_hash": "x"}
    assert Settings(**base).operator_allow_codex is False
    calls = []
    monkeypatch.setattr(operator_worker, "with_fallback", lambda *a: calls.append(a) or "wrapped")
    monkeypatch.setattr(operator_worker, "invoker", lambda *a: "claude")
    assert operator_worker.select_invoker(Settings(**base), Path("/h")) == "claude" and calls == []
    assert operator_worker.select_invoker(Settings(**base, operator_allow_codex=True), Path("/h")) == "wrapped"


def test_codex_fallback_runs_read_only_without_network():
    cmd = operator_worker.build_codex_command("/c", "gpt", "/state", "/state/r.json")
    assert cmd[cmd.index("-s") + 1] == "read-only"
    assert cmd[cmd.index("-o") + 1] == "/state/r.json"
    assert not [c for c in cmd if "network_access" in c] and "danger-full-access" not in cmd


def test_claude_operator_cannot_read_secret_files():
    cmd = operator_worker.build_command("/c", "m")
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    for rule in ("Read(**/.env*)", "Read(~/.config/research-hub/**)", "Read(~/.ssh/**)",
                 "Read(~/.claude/**)", "Read(~/.codex/**)"):
        assert rule in denied


# 리뷰 반영(2026-12-08)
def test_claude_operator_cannot_read_process_or_service_files():
    cmd = operator_worker.build_command("/c", "m")
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    for rule in ("Read(//proc/**)", "Read(//sys/**)", "Read(~/.config/systemd/**)", "Read(//etc/systemd/**)"):
        assert rule in denied


def test_claude_runs_in_the_operator_state_folder(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": '{"action": "wait"}'}), "")

    monkeypatch.setattr(operator_worker.subprocess, "run", fake_run)
    settings = Settings(database_url="x", session_secret="x", admin_password_hash="x", operator_claude_bin="/c",
                        operator_state_dir=str(tmp_path))
    operator_worker.invoker(settings, Path("/h"))("p", str(tmp_path / "r.json"))
    assert seen["cwd"] == str(tmp_path)


def test_answer_parsing_survives_braces_in_prose():
    text = ('로그에 {"err": 1} 같은 줄이 있었다.\n'
            '```json\n{"action": "retry", "diagnosis": "a {b} c"}\n```\n끝 {주석}')
    assert operator_worker._json_object(text) == {"action": "retry", "diagnosis": "a {b} c"}


def test_answer_without_an_action_is_rejected():
    assert operator_worker._json_object('{"diagnosis": "x"}') is None


def test_codex_does_not_reuse_an_old_answer(monkeypatch, tmp_path):
    path = tmp_path / "r.json"
    path.write_text('{"action": "retry"}')
    monkeypatch.setattr(operator_worker.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    settings = Settings(database_url="x", session_secret="x", admin_password_hash="x",
                        operator_state_dir=str(tmp_path), operator_codex_bin="/c")
    result, error = operator_worker.codex_invoker(settings, Path("/h"))("p", str(path))
    assert result is None and error


def test_codex_only_mode_does_not_run_the_operator_unless_allowed(monkeypatch):
    base = {"database_url": "x", "session_secret": "x", "admin_password_hash": "x"}
    monkeypatch.setattr(operator_worker.router, "forced_provider", lambda: "codex")
    assert operator_worker.select_invoker(Settings(**base), Path("/h")) is None
    assert operator_worker.select_invoker(Settings(**base, operator_allow_codex=True), Path("/h")) is not None
