# 허브 머신에서 작업을 전용 계정으로 실행하기 (2026-12-10)

## 왜

허브 머신(spark-dbb1)에서 허브 서비스는 `shlee`로 돈다. `run` 단계는 모델이 정한 셸 명령을 격리 없이 실행하므로, 같은 `shlee`로 노드 에이전트를 돌리면 작업 명령이 허브 비밀값(`~/research-hub/.env`의 텔레그램·운영자 Claude·Gmail·ERP 토큰, DB 비밀번호, 세션 비밀값)을 읽을 수 있다. 권한 600은 같은 사용자에게는 보호가 되지 않고, `shlee`는 docker 그룹이라 사실상 root다.

2026-12-08에는 허브 머신의 노드를 끄는 것으로 막았다. 2026-12-10부터는 작업 전용 사용자 `rhagent`를 두고 노드 에이전트를 그 계정으로 돌린다. 운영체제의 사용자 분리로 막으므로 샌드박스 규칙을 따로 관리하지 않아도 되고, GPU는 그대로 쓴다.

`rhagent`의 조건:

- sudo·docker 그룹에 넣지 않는다(`id rhagent` → `groups=rhagent`뿐).
- `/home/shlee`는 750이라 읽을 수 없다. 허브 체크아웃, `.env`, `~/.config/research-hub/admin-password`가 모두 여기 있다.
- 비밀값을 프로세스 인자에 두지 않는다. `/proc`에 hidepid가 없어 `rhagent`도 다른 사용자의 명령줄을 볼 수 있다.
- GitHub 자격증명이 없다. 에이전트 코드는 허브 체크아웃에서 복사한다(아래 3절).

남는 노출: `rhagent`도 루프백 서비스(Postgres 5440·5441은 비밀번호 필요, Neo4j 7687, Ollama 11434, plasma-kg-api 8077·8078)에 접속할 수 있다. 이 머신에 옮겨 온 프로젝트의 `.env`(예: plasma-kg의 `server/.env`)는 그 프로젝트 작업이 쓰는 값이라 `rhagent`가 읽는다.

## 1. 계정 만들기 (sudo, 한 번)

```bash
sudo useradd -m -s /bin/bash -c "research-hub agent" rhagent
sudo chmod 750 /home/rhagent
sudo install -d -m 700 -o rhagent -g rhagent /home/rhagent/.ssh
echo "<관리용 맥 공개키>" | sudo tee /home/rhagent/.ssh/authorized_keys >/dev/null
sudo chown rhagent:rhagent /home/rhagent/.ssh/authorized_keys && sudo chmod 600 /home/rhagent/.ssh/authorized_keys
sudo loginctl enable-linger rhagent      # 로그아웃해도 사용자 서비스가 돈다
```

이후 작업은 맥에서 `ssh -l rhagent dgx-spark-2`로 한다.

## 2. 에이전트 설치

```bash
# 코드: 허브 체크아웃의 커밋된 내용만 복사
ssh dgx-spark-2 'cd ~/research-hub && git archive HEAD agent deploy pyproject.toml' \
  | ssh -l rhagent dgx-spark-2 'mkdir -p ~/research-hub && tar x -C ~/research-hub'

# 노드 토큰: 재발급한 값을 화면에 내지 않고 바로 파일로
ssh dgx-spark-2 'cd ~/research-hub && set -a && . ./.env && set +a && ~/.local/bin/uv run --frozen python -m hub.cli rotate-token spark-dbb1 | tail -1' \
  | ssh -l rhagent dgx-spark-2 'read -r T; umask 077; mkdir -p ~/.config/research-hub;
      printf "HUB_URL=http://100.119.37.42:8020\nHUB_NODE_TOKEN=%s\nAGENT_DISK_PATH=/home\n" "$T" > ~/.config/research-hub/agent.env'

# Claude CLI: shlee에 설치된 같은 버전을 복사(원격 설치 스크립트는 쓰지 않는다)
ssh dgx-spark-2 'cat ~/.local/share/claude/versions/<버전>' \
  | ssh -l rhagent dgx-spark-2 'mkdir -p ~/.local/share/claude/versions ~/.local/bin && cat > ~/.local/share/claude/versions/<버전>
      && chmod 755 ~/.local/share/claude/versions/<버전> && ln -sf ~/.local/share/claude/versions/<버전> ~/.local/bin/claude'
```

Claude 로그인은 이 노드 전용 `claude setup-token` 토큰을 `agent.env`의 `AGENT_CLAUDE_OAUTH_TOKEN=`에 넣는다(운영자 토큰과 따로 두어야 하나만 폐기할 수 있다). 토큰은 인자가 아니라 표준입력으로 넘긴다.

```bash
ssh -t -l rhagent dgx-spark-2 'read -rsp "token: " T && echo && printf "AGENT_CLAUDE_OAUTH_TOKEN=%s\n" "$T" >> ~/.config/research-hub/agent.env'
```

Codex 로그인은 두지 않았으므로 노드 라벨에서 `codex`를 뺀다(`gpu`, `claude`, `hub`).

```bash
ssh -l rhagent dgx-spark-2 'mkdir -p ~/.config/systemd/user && cp ~/research-hub/deploy/systemd/research-hub-agent.service ~/.config/systemd/user/
    && systemctl --user daemon-reload && systemctl --user enable --now research-hub-agent'
ssh dgx-spark-2 'cd ~/research-hub && set -a && . ./.env && set +a && ~/.local/bin/uv run --frozen python -m hub.cli enable-node spark-dbb1'
```

`shlee`의 `research-hub-agent`는 꺼 둔 채로 둔다(`systemctl --user is-enabled research-hub-agent` → disabled).

## 3. 에이전트 갱신

`rhagent`는 GitHub에 접근하지 않는다. 허브 체크아웃을 갱신한 뒤 2절의 코드 복사를 다시 하고 재시작한다. 모델 단계가 도는 중에 재시작하면 그 단계가 끊기므로 노드가 비어 있을 때 한다.

```bash
ssh dgx-spark-2 'cd ~/research-hub && git archive HEAD agent deploy pyproject.toml' \
  | ssh -l rhagent dgx-spark-2 'tar x -C ~/research-hub && systemctl --user restart research-hub-agent'
```

## 4. 프로젝트를 이 노드로 옮기기

작업 디렉터리는 `rhagent`가 읽을 수 있는 곳(`/home/rhagent/...`)에 있어야 한다. `shlee` 홈의 데이터는 ACL을 준 임시 tar로 옮긴다.

```bash
# shlee로
d=$(mktemp -d /tmp/pkx.XXXX); chmod 711 $d; umask 077
tar cf $d/p.tar -C /home/shlee <폴더>; setfacl -m u:rhagent:r $d/p.tar
# rhagent로
tar xf $d/p.tar -C ~
# shlee로
rm -rf $d
```

복사본 안의 절대 경로(`/home/shlee/<폴더>`: 설정 파일, venv 실행 스크립트의 shebang)를 `/home/rhagent/<폴더>`로 바꾸고, 허브에서 프로젝트 작업 디렉터리를 새 경로로 바꾼 뒤 `pin-project <slug> spark-dbb1`로 고정한다. 셀렉터가 비어 있는 프로젝트는 모든 노드에 배정될 수 있으므로, 경로가 `shlee` 홈에 있는 프로젝트는 그 경로가 있는 노드에 고정한다.

경로 치환은 git이 추적하지 않는 파일(`.env`, venv, 상태 파일)에만 한다. 추적되는 파일을 고치면 그 프로젝트의 커밋 이력과 잠금(지문) 검사가 어긋나므로, 그런 파일의 경로는 프로젝트 작업으로 고친다.

옮긴 프로젝트(2026-12-10): plasma-kg → `/home/rhagent/plasma-kg/repo`(venv 포함 8.3 GB). plasma-kg-api·ingest 타이머는 계속 `shlee`의 원본에서 돈다. 두 사본은 이후 따로 바뀐다. 추적되는 스크립트 21개(`scripts/run_*.sh`, `board/plasma_common.py` 등)에 `/home/shlee/plasma-kg`가 박혀 있어, 이 스크립트를 쓰는 작업은 경로를 변수로 바꾸고 `scripts/run_scripts_gate.json`을 갱신하는 일부터 해야 한다. `server/.env`의 Codex 경로도 `shlee` 것이고 `rhagent`에는 Codex 로그인이 없다.

## 5. 확인

```bash
ssh -l rhagent dgx-spark-2 'id; ls /home/shlee; docker ps'     # groups=rhagent, 둘 다 권한 거부
ssh -l rhagent dgx-spark-2 'systemctl --user is-active research-hub-agent'   # active
```

허브 화면의 머신 목록에서 spark-dbb1의 마지막 응답이 수 초 이내면 된다.

## 되돌리기

```bash
ssh -l rhagent dgx-spark-2 'systemctl --user disable --now research-hub-agent'
ssh dgx-spark-2 'cd ~/research-hub && set -a && . ./.env && set +a && ~/.local/bin/uv run --frozen python -m hub.cli disable-node spark-dbb1'
```

`shlee`로 에이전트를 다시 켜지 않는다. 그러면 1절 이전의 노출로 돌아간다.

## 운영자와 Codex

운영자가 Codex로 판단하게 하려면(Claude 로그인이 죽었을 때의 대체 판단, 그리고 `HUB_AI_PROVIDER=codex` 모드) `.env`에 `HUB_OPERATOR_ALLOW_CODEX=true`를 넣고 운영자를 재시작한다. 운영자는 `shlee`로 돌고, Codex는 읽기 전용 샌드박스에서도 셸을 쓰고 docker 소켓과 같은 사용자의 파일에 닿으므로, 켜는 것은 그 위험을 받아들이는 결정이다. 끈 상태의 Codex 전용 모드에서는 운영자가 판단하지 않고 대기한다.

## 다른 노드에서 허브 머신으로 들어오는 SSH

`shlee`의 `~/.ssh/authorized_keys`에 `shlee@spark-2588` 키가 있다. spark-2588에서 도는 작업 명령은 이 키로 허브 머신의 `shlee`로 들어와 비밀값을 읽을 수 있다. 이 키가 하는 일을 확인한 뒤 지우거나, 쓰는 명령만 허용하도록 `command="..."`, `restrict` 옵션을 붙인다(미해결).
