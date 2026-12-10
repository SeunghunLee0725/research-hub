from decimal import Decimal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUB_", env_file=".env", extra="ignore", frozen=True)

    database_url: str
    session_secret: str
    admin_password_hash: str
    offline_after_seconds: int = 90
    timezone: str = "Asia/Seoul"
    session_max_age_seconds: int = 7 * 24 * 3600
    public_url: str = "http://localhost:8020"
    # Board API (/board/v1) for an outside orchestrator such as Paperclip: sha256 hex of its bearer token.
    # Unset keeps the API off.
    board_token_hash: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_topic_id: str | None = None
    # Hub operator: a Claude model run on the hub that reviews tasks left in "problem" and gets them going.
    operator_enabled: bool = True
    operator_model: str = "claude-fable-5-1"
    operator_claude_bin: str | None = None  # default: ~/.local/bin/claude, else `claude` on PATH
    # Lets Codex judge: as the fallback when the Claude login is dead, and at all in HUB_AI_PROVIDER=codex mode.
    # Off by default: Codex runs a shell, and its read-only sandbox still reaches the docker socket and same-user files.
    operator_allow_codex: bool = False
    operator_codex_bin: str | None = None  # fallback when the operator's Claude login fails; default ~/.npm-global/bin/codex
    operator_codex_model: str | None = None  # None: the Codex CLI default
    operator_oauth_token: str | None = None  # `claude setup-token`; lets the operator run when node logins expire
    operator_every_seconds: int = 300
    operator_after_minutes: int = 20  # how long a task must sit quietly in "problem" before the operator looks
    operator_limit: int = 3  # interventions per task before the researcher is asked
    operator_timeout_minutes: int = 30
    operator_state_dir: str = "~/.local/state/research-hub/operator"

    # R&BD AI 가 읽는 ERP. 토큰은 ERP 「API 토큰」 화면에서 발급한 erpk_ 읽기 전용 토큰이다.
    # HUB_ 접두사라 operator 가 부르는 모델 프로세스에는 넘어가지 않는다.
    erp_base_url: str | None = None
    erp_token: str | None = Field(default=None, repr=False)

    # R&BD AI 승인 전용 봇(연구 알림 봇과 따로). 승인자는 쉼표로 나눈 텔레그램 사용자 id.
    rnbd_telegram_bot_token: str | None = Field(default=None, repr=False)
    rnbd_telegram_chat_id: str | None = None
    rnbd_telegram_approver_ids: str | None = None
    rnbd_approval_max_age_days: int = 3

    # 견적 수신함: cto@ Gmail 의 「견적」 라벨만 gmail.readonly 로 읽는다. 토큰은 hub.gmail_auth 로 받는다.
    gmail_client_id: str | None = None
    gmail_client_secret: str | None = Field(default=None, repr=False)
    gmail_refresh_token: str | None = Field(default=None, repr=False)
    gmail_label: str = "견적"
    gmail_extra_query: str = ""  # 예: "-from:q-solutions.net" 로 우리 쪽 회신·내부 메일 제외
    quote_store_dir: str = "~/.local/share/research-hub/quotes"
    inbox_every_seconds: int = 300
    rnbd_extract_model: str = "claude-opus-5-5"
    rnbd_extract_timeout_minutes: int = 10
    # C-3 비교: 과거 단가 중앙값에서 이만큼 벗어나면 표시, 납기가 이 일수를 넘으면 표시
    rnbd_price_tolerance: Decimal = Decimal("0.2")
    rnbd_lead_time_warn_days: int = 56
