"""research-hub node agent: reports machine state to the hub. Standard library only."""
import argparse
import logging
import os
import shutil
import socket
import sys
import time
from pathlib import Path

from agent import __version__
from agent.client import HubClient, HubError
from agent.config import load_config
from agent.executor import Executor
from agent.probes import gpu, logins, quota, system
from agent.schedule import Schedule
from agent.sync import Syncer

INTERVALS = {"heartbeat": 30, "logins": 300, "quota": 600, "sync": 20}
log = logging.getLogger("research-hub-agent")


def _binary(name: str, home: Path) -> str:
    local = home / ".local/bin" / name
    return str(local) if local.exists() else shutil.which(name) or name


def _codex_bin(cfg, home: Path) -> str:
    return cfg.codex_bin or _binary("codex", home)


def _job(name: str, cfg, home: Path) -> list[tuple[str, dict]]:
    claude_bin, codex_bin = _binary("claude", home), _codex_bin(cfg, home)
    if name == "heartbeat":
        metrics = {**system.collect(cfg.disk_path), **gpu.collect()}
        return [("/agent/v1/heartbeat", {"agent_version": __version__, "hostname": socket.gethostname(),
                                         "metrics": metrics})]
    if name == "logins":
        return [("/agent/v1/logins", logins.collect(claude_bin, codex_bin, home))]
    return [("/agent/v1/quota", quota.safe("claude", lambda: quota.claude_usage(home))),
            ("/agent/v1/quota", quota.safe("codex", lambda: quota.codex_usage(codex_bin)))]


def apply_login_token(cfg, environ: dict) -> dict:
    """A long-lived token from `claude setup-token` keeps model steps and probes working after the
    node's interactive OAuth session expires. Returned, not mutated, so main can install it once."""
    if not cfg.claude_oauth_token:
        return environ
    return {**environ, "CLAUDE_CODE_OAUTH_TOKEN": cfg.claude_oauth_token}


def reload_login_token(path: Path, environ: dict) -> str | None:
    """A token replaced in agent.env reaches new model steps without restarting the agent (restarting while a
    model step runs kills it). Returns the new token, or None when nothing changed or the file cannot be read."""
    try:
        token = load_config(path).claude_oauth_token
    except (OSError, ValueError) as exc:
        log.warning("로그인 토큰 다시 읽기 실패: %s", exc)
        return None
    return token if token and token != environ.get("CLAUDE_CODE_OAUTH_TOKEN") else None


def loop(cfg, home: Path, config_path: Path | None = None) -> None:
    os.environ.update(apply_login_token(cfg, {}))
    client, schedule = HubClient(cfg.hub_url, cfg.token), Schedule(INTERVALS)
    syncer = Syncer(client)
    executor = Executor(client, home / ".local/state/research-hub", _binary("claude", home), cfg.model,
                        codex_bin=_codex_bin(cfg, home), codex_model=cfg.codex_model,
                        codex_sandbox=cfg.codex_sandbox, codex_effort=cfg.codex_effort) if cfg.execute else None
    while True:
        now = time.monotonic()
        if executor is not None:
            try:
                executor.tick(time.time())
            except Exception:
                log.exception("executor tick failed")
        due = schedule.due(now)
        for name in due:
            if name == "logins" and config_path is not None:
                token = reload_login_token(config_path, os.environ)
                if token:
                    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = token
                    log.info("agent.env 의 새 Claude 로그인 토큰을 적용했다")
            if name == "sync":
                syncer.run()
                continue
            try:
                for path, payload in _job(name, cfg, home):
                    client.post(path, payload)
            except HubError as exc:
                log.warning("%s 전송 실패: %s", name, exc)
            except Exception:
                log.exception("%s 수집 실패", name)
        schedule = schedule.mark(due, now)
        time.sleep(5)


def main() -> int:
    parser = argparse.ArgumentParser(prog="research-hub-agent")
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/research-hub/agent.env")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        log.error("설정 오류: %s", exc)
        return 2
    loop(cfg, Path.home(), args.config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
