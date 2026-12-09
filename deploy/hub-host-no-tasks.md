# 허브 머신에서 작업 실행을 멈추는 절차 (2026-12-08)

## 왜

허브 머신(spark-dbb1)에서는 노드 에이전트가 허브와 같은 사용자(`shlee`)로 돈다. `run` 단계는 모델이 정한 셸 명령을 격리 없이 실행하고, `shlee`는 docker 그룹이라 사실상 root다. 그래서 작업 명령이 허브 비밀값(`.env`의 텔레그램 토큰, 운영자 Claude 토큰, DB 비밀번호, 세션 비밀값)과 앞으로 넣을 ERP 토큰을 읽을 수 있다. Ubuntu 24.04는 비특권 사용자 네임스페이스를 막고 있어 `systemd-run --user` 샌드박스로는 막을 수 없다.

결정: 허브 머신은 작업을 실행하지 않는다. 운영자 모델은 읽기 도구만 쓴다(코드 변경은 이 절차와 같은 커밋에 있다).

## 0. 사전 확인

```bash
# 허브 머신에서
cd ~/research-hub
git status -s            # 커밋 안 된 수정이 없어야 한다(Codex 전용 모드 수정은 이 브랜치에 합쳐져 있다)
```

진행 중인 단계가 spark-dbb1에 있으면 끝날 때까지 기다린다. `disable-node`가 실행 중인 단계를 보면 거부한다.

## 1. 코드 반영

```bash
cd ~/research-hub
git fetch && git checkout main && git pull --ff-only
uv sync --frozen
systemctl --user restart research-hub research-hub-scheduler research-hub-operator
```

## 2. 프로젝트 이전과 노드 끄기

```bash
cd ~/research-hub
set -a; . ./.env; set +a
uv run python -m hub.cli pin-project ambulance-aerosol-sweep spark-2588   # 작업 디렉터리가 spark-2588에도 있다
# plasma-kg: 아래 "남은 결정" 참고. 정하기 전에는 옮기지 않는다
uv run python -m hub.cli disable-node spark-dbb1
systemctl --user disable --now research-hub-agent
```

## 3. 다른 노드에서 허브 머신으로 들어오는 SSH 막기

`~/.ssh/authorized_keys`에 `shlee@spark-2588` 키가 있다. spark-2588에서 도는 작업 명령은 이 키로 허브 머신에 들어와 비밀값을 읽을 수 있다. 이 키가 하는 일을 확인한 뒤 지우거나, 쓰는 명령만 허용하도록 `command="..."`, `restrict` 옵션을 붙인다.

## 4. 확인

```bash
systemctl --user is-active research-hub-agent        # inactive
uv run python -m hub.cli disable-node spark-dbb1     # 이미 꺼져 있어도 0
journalctl --user -u research-hub-operator --since "-10min" | tail
```

허브 화면에서 spark-dbb1이 머신 목록에서 빠지고, ambulance-aerosol-sweep의 노드가 spark-2588로 보이면 된다.

## 5. 비밀값 교체 (권장)

노출됐다는 증거는 없지만, 노출될 수 있는 상태가 길었다. 텔레그램 봇 토큰(BotFather `/revoke`), 운영자 Claude 토큰(`claude setup-token` 재발급), `HUB_SESSION_SECRET`, board 토큰 순으로 교체한다. DB 비밀번호는 컨테이너가 로컬 루프백에만 열려 있어 우선순위가 낮다. 평문 파일 `~/.config/research-hub/admin-password`는 지운다.

## 되돌리기

```bash
uv run python -m hub.cli enable-node spark-dbb1
systemctl --user enable --now research-hub-agent
uv run python -m hub.cli pin-project ambulance-aerosol-sweep spark-dbb1
```

운영자가 Codex로 판단하게 하려면(Claude 로그인이 죽었을 때의 대체 판단, 그리고 `HUB_AI_PROVIDER=codex` 모드) `.env`에 `HUB_OPERATOR_ALLOW_CODEX=true`를 넣고 운영자를 재시작한다. Codex는 읽기 전용 샌드박스에서도 셸을 쓰고 docker 소켓과 같은 사용자의 파일에 닿으므로, 켜는 것은 그 위험을 받아들이는 결정이다. 끈 상태의 Codex 전용 모드에서는 운영자가 판단하지 않고 대기한다.

## 남은 결정

plasma-kg는 spark-dbb1에 고정돼 있고, 작업 디렉터리(`/home/shlee/plasma-kg/repo`)가 spark-2588에는 없으며, spark-dbb1의 Neo4j·plasma-kg-api·Ollama를 쓴다. 선택지는 spark-2588에 작업 환경을 새로 만드는 것, 또는 허브를 작업이 돌지 않는 다른 머신으로 옮기는 것이다. 정할 때까지 plasma-kg에는 새 작업을 승인하지 않는다.
