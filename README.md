# research-hub

소수의 연구용 머신(현재 DGX Spark 2대)에서 AI 연구 작업을 돌리는 오케스트레이터와 노드 에이전트.

설계 원칙
- **프로젝트당 작업 1개.** DB 부분 유니크 인덱스(`one_active_task_per_project`)로 강제한다.
- **상태 저장소는 Postgres 하나.** 파일·Redis에 상태를 흩지 않는다.
- **승인은 두 번뿐.** 시작 승인과 결과 승인 (P3).
- **노드는 pull 방식.** 에이전트가 허브에 접속한다. 노드에 인바운드 포트를 열지 않는다.
- **Tailscale 전용.** 허브는 tailnet 주소에만 바인딩한다. `0.0.0.0` 금지.

## 구성

| 경로 | 역할 |
|---|---|
| `hub/` | FastAPI 오케스트레이터: 에이전트 API(`/agent/v1/*`), 현황 웹(`/`), CLI |
| `agent/` | 노드 에이전트. **표준 라이브러리만** 사용. GPU·메모리·디스크, Claude/Codex 로그인, 구독 사용량 보고 |
| `migrations/` | Alembic 스키마 |
| `deploy/` | Postgres compose, systemd user 유닛, 에이전트 설치 스크립트 |

에이전트는 자격증명을 **읽기만** 한다. 토큰을 갱신하거나 다시 쓰지 않으며, 이메일·조직 ID 같은 식별 정보는 허브로 보내지 않는다.

## 허브 설치

```bash
git clone https://github.com/SeunghunLee0725/research-hub ~/research-hub && cd ~/research-hub
cp .env.example .env && chmod 600 .env        # 값 채우기
uv sync --frozen
uv run python -m hub.cli hash-password         # 결과를 HUB_ADMIN_PASSWORD_HASH에
docker compose --env-file .env -f deploy/docker-compose.yml up -d
cp deploy/systemd/research-hub*.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now research-hub research-hub-scheduler research-hub-operator
```

### 로그인이 끊겨도 멈추지 않게

머신의 Claude 로그인(OAuth)은 8시간마다 갱신되고, 갱신에 실패하면 CLI 가 자격증명을 통째로 비운다. 그러면
Claude 단계는 `auth` 로 분류되어 Codex 가 살아 있으면 Codex 로, 아니면 30분 간격으로 기다린다(시도 횟수를 쓰지 않는다).
토큰이 썩지 않게 하려면 `claude setup-token` 으로 장기 토큰을 만들어 두 곳에 넣는다.

- 각 머신 `~/.config/research-hub/agent.env` 의 `AGENT_CLAUDE_OAUTH_TOKEN`
- 허브 `.env` 의 `HUB_OPERATOR_OAUTH_TOKEN` (운영자용)

### 운영자 (research-hub-operator)

작업이 `problem` 으로 20분 넘게 조용히 남아 있으면(노드 쪽 진단 단계가 실패했거나 수정이 소용없었을 때) 허브 머신에서
`claude-fable-5-1` 을 불러 작업 기록·단계 오류·머신 로그인 상태·사용량을 통째로 보여 주고 조치 하나를 받는다.
retry(다른 레인 지정 가능) · fix(에이전트에게 그대로 적용) · wait(사람이 할 일을 텔레그램으로) · escalate(사람 결정).
작업당 3회(`HUB_OPERATOR_LIMIT`)까지 개입하고 그 뒤에는 연구자에게 넘긴다. 결정은 `operator_decisions` 와 작업 이벤트에 남는다.

## 머신 추가

```bash
# 허브에서
uv run python -m hub.cli add-node spark-xyz --labels gpu,claude,codex   # 토큰은 한 번만 표시
# 새 머신에서 (저장소를 ~/research-hub에 clone한 뒤)
deploy/install_agent.sh http://<hub-tailscale-ip>:8020 <token>
```

## 프로젝트 등록

```bash
uv run python -m hub.cli add-project plasma-kg "플라즈마 KG" /path/to/workdir --node-labels gpu
```

## Codex 전용 실행

허브 `.env`에 `HUB_AI_PROVIDER=codex`를 설정하고 허브·스케줄러·운영자 서비스를 재시작한다.
systemd 유닛의 `EnvironmentFile`을 통해 모든 허브 프로세스에 적용된다. CLI로 직접 실행할 때도
이 환경변수를 전달해야 한다. 기본값 `auto`는 기존 Claude/Codex 자동 라우팅이다.
Codex 전용 모드에서는 모든 AI 단계와 운영자 판단이 Codex를 사용하며, 할당량·로그인 오류가 나도
Claude로 전환하지 않는다. 실행 중인 단계는 유지하며, 기존 대기 단계와 이후 재시도는
노드에 할당할 때 Codex로 변경한다. Codex 라벨이 없는 노드에는 AI 단계를 할당하지 않는다.
운영자는 이 모드에서 `HUB_OPERATOR_ALLOW_CODEX=true` 일 때만 판단한다. Codex 는 읽기 전용 샌드박스에서도 셸을 쓰고
docker 소켓과 같은 사용자의 파일에 닿기 때문이다(Claude 운영자는 읽기 도구만 쓴다). 자세한 사정은 `deploy/hub-host-agent-user.md`.

## 테스트

```bash
docker run -d --name research-hub-pg-test -e POSTGRES_DB=hub_test -e POSTGRES_USER=hub \
  -e POSTGRES_PASSWORD=hub -p 127.0.0.1:5441:5432 postgres:16-alpine
uv run pytest --cov
```

## 로드맵

- [x] P1 뼈대: 스키마, 에이전트 heartbeat·로그인·사용량, 현황판
- [x] P2 실행: 작업·단계 실행, 긴 작업 추적, 텔레그램 알림
- [x] P3 승인: 시작·결과 승인, 결과 카드
- [x] P4 분업: Claude/Codex 단계별 라우팅, 교차 검증
- [ ] P5 이전: 기존 자율 루프 정리
