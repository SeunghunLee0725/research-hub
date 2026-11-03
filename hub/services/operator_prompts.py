"""The brief the hub operator gets: what is stuck, what it may inspect, and the one decision it must return."""
import json

SCHEMA = ('{"diagnosis": str(확인한 원인, 근거 포함), "category": "infra"|"task"|"unknown", '
          '"action": "retry"|"fix"|"wait"|"escalate", "confidence": "high"|"medium"|"low", '
          '"model": "claude"|"codex"|null, "fix": str|null, "note_for_agent": str|null, '
          '"human_message": str|null, "wait_minutes": int|null}')

ACTIONS = """- retry: 멈춘 단계를 다시 돌린다. model 로 레인을 지정할 수 있다(예: Claude 로그인이 죽었고 Codex 가 살아 있으면 "codex").
  note_for_agent 에 적은 메모는 그 단계의 프롬프트 끝에 "운영자 메모"로 붙는다(무엇을 피하고 무엇을 확인할지).
- fix: 작업 자체의 문제(코드·명령·데이터·형식)다. fix 에 어느 파일의 무엇을 왜 고칠지 두세 문장으로 적으면 허브가
  에이전트에게 그대로 적용시킨다(모델 단계면 프롬프트에, run 단계면 구현 단계를 먼저 만든다). confidence 가 low 면 연구자 확인으로 남는다.
- wait: 지금은 아무 조치도 소용없는 상태다(모든 레인 로그인 만료, 머신 오프라인, 사용량 한도). wait_minutes 뒤에 다시 본다.
  사람이 해야 할 일이 있으면 human_message 에 머신 이름과 명령까지 정확히 적는다(예: "spark-dbb1 에서 `claude login` 실행").
- escalate: 연구 판단·예산·데이터 삭제처럼 사람만 결정할 수 있을 때만. human_message 에 결정할 내용을 적는다."""

RULES = """- 조사만 한다. 파일 수정, 서비스 재시작, git push, 작업 디렉터리 변경, 비밀값(.env·토큰) 출력은 하지 않는다.
- 이 머신이 허브다. 볼 수 있는 것: `journalctl --user -u research-hub-agent -u research-hub-scheduler --since "-2h"`,
  이 머신에 있는 프로젝트 작업 디렉터리의 로그·결과 파일(.research-hub/steps/<id>/), 다른 머신은 ssh 가 되면 같은 경로.
  ssh 가 안 되면 아래 허브 기록만으로 판단하고 그렇게 밝힌다.
- 같은 실패가 반복됐다면 이전 운영자 판단과 다른 조치를 고른다. 같은 조치를 다시 내지 않는다.
- 로그인 만료(auth)·사용량 한도는 작업 문제가 아니다: 다른 레인이 살아 있으면 retry(model=그 레인), 아니면 wait + human_message.
- 사람 제출·사람 판정을 기다리는 방안은 내지 않는다(연구 판단은 에이전트에게 맡겨져 있다). 사람에게 넘기는 것은 로그인·하드웨어·예산 같은 운영 문제뿐이다.
- diagnosis 는 로그·기록에서 확인한 사실로 쓰고, 추측이면 그렇게 밝힌다. 한국어로 쓴다.
- 끝나면 반드시 결과 파일에 JSON 하나만 쓴다. 다른 형식·다른 경로는 실패로 처리된다."""


def build_operator_prompt(context: dict, result_path: str) -> str:
    bundle = json.dumps(context, ensure_ascii=False, indent=1, default=str)[:60000]
    return f"""당신은 연구 허브(research-hub)의 운영자다. 아래 작업은 에이전트가 여러 번 시도했지만 계속 실패해 "problem" 으로 남아 있다.
왜 막혔는지 원인을 확인하고, 허브가 지금 실행할 수 있는 조치 하나를 고른다. 목표는 작업이 다시 진행되는 것이다.

## 허브 기록 (프로젝트·작업·단계·이벤트·머신·이전 운영자 판단)
{bundle}

## 고를 수 있는 조치
{ACTIONS}

## 규칙
{RULES}

결과 파일: {result_path}
형식: {SCHEMA}
"""
