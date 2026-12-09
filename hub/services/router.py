"""Chooses Claude or Codex for each step: role-based default, quota pressure, and error fallback."""
import os

PREFERRED = {"plan": "claude", "implement": "claude", "run": "none", "review": "claude",
             "analyze": "claude", "verify": "codex", "report": "claude", "approve": "claude",
             "diagnose": "claude", "charter": "claude", "direct": "claude"}
PRESSURE_PCT = 85.0
SWITCHABLE = {"session_limit", "auth", "refusal", "sandbox"}
_ALTERNATE = {"claude": "codex", "codex": "claude"}


def forced_provider() -> str | None:
    provider = os.environ.get("HUB_AI_PROVIDER", "auto")
    if provider not in ("auto", "codex"):
        raise ValueError("HUB_AI_PROVIDER must be auto or codex")
    return None if provider == "auto" else provider


def alternate(model: str) -> str | None:
    forced = forced_provider()
    if forced:
        return forced if model in _ALTERNATE and model != forced else None
    return _ALTERNATE.get(model)


def usage_from_windows(windows_by_provider: dict[str, list[dict]]) -> dict[str, float | None]:
    return {provider: max((w["used_percent"] for w in windows), default=None)
            for provider, windows in windows_by_provider.items()}


def _pressed(usage: dict[str, float | None], model: str) -> bool:
    value = usage.get(model)
    return value is not None and value >= PRESSURE_PCT


def choose_model(kind: str, usage: dict[str, float | None], available: frozenset[str] | None = None) -> str:
    """available: lanes with a working login on the project's machines; None means "assume both"."""
    preferred = PREFERRED[kind]
    forced = forced_provider()
    if forced and preferred != "none":
        return forced
    other = alternate(preferred)
    if other is None:
        return preferred
    if available is not None and preferred not in available and other in available:
        return other
    if _pressed(usage, preferred) and not _pressed(usage, other):
        return other
    return preferred
