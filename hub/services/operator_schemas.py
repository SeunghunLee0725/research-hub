"""What the hub operator must answer with, and the actions the hub is willing to carry out for it."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ACTIONS = ("retry", "fix", "wait", "escalate")
DEFAULT_WAIT_MINUTES = 30


class OperatorResult(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    diagnosis: str = Field(min_length=1, max_length=3000)
    category: Literal["infra", "task", "unknown"] = "unknown"
    action: Literal["retry", "fix", "wait", "escalate"]
    confidence: Literal["high", "medium", "low"] = "medium"
    model: Literal["claude", "codex"] | None = None
    fix: str | None = Field(default=None, max_length=3000)
    note_for_agent: str | None = Field(default=None, max_length=3000)
    human_message: str | None = Field(default=None, max_length=2000)
    wait_minutes: int | None = Field(default=None, ge=5, le=24 * 60)

    @model_validator(mode="after")
    def _complete(self):
        if self.action == "fix" and not (self.fix or "").strip():
            raise ValueError("action=fix 에는 fix 설명이 필요합니다")
        if self.action == "escalate" and not (self.human_message or "").strip():
            raise ValueError("action=escalate 에는 human_message(사람이 할 일)가 필요합니다")
        if self.action == "wait" and self.wait_minutes is None:
            return self.model_copy(update={"wait_minutes": DEFAULT_WAIT_MINUTES})
        return self


def validate_operator_result(result: dict | None) -> OperatorResult:
    try:
        return OperatorResult.model_validate(result or {})
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "(최상위)"
        raise ValueError(f"운영자 결과 형식 오류: {where} — {first['msg']}") from exc
