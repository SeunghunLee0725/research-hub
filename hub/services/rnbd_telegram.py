"""R&BD AI 전용 텔레그램 봇: 승인 요청을 버튼으로 보내고, 정한 승인자가 누른 버튼만 받는다.

Hub 는 tailnet 전용이라 웹훅을 받을 수 없어 getUpdates 로 버튼 응답만 가져온다.
연구 알림 봇과 토큰을 나눠, 승인 버튼이 연구 알림방에 섞이지 않게 한다.
"""
import json
import logging
import re
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from hub.db.rnbd import ActionApproval
from hub.services import rnbd_approvals as ap

log = logging.getLogger(__name__)

Call = Callable[[str, dict], Any]
_DATA = re.compile(r"^ap:(\d+):([yn])$")
_ACTION_LABEL = {"gate_pass": "게이트 통과", "mail_send": "메일 발송", "external_share": "외부 공유"}
_POLL_SECONDS = 25


def parse_approver_ids(text: str | None) -> set[int]:
    if not text:
        return set()
    return {int(part.strip()) for part in text.split(",") if part.strip()}


def _telegram_call(token: str) -> Call:
    def call(method: str, params: dict) -> Any:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=_POLL_SECONDS + 10) as response:
            body = json.loads(response.read())
        if not body.get("ok"):
            raise RuntimeError(f"telegram {method} 실패: {body.get('description')}")
        return body["result"]
    return call


class RnbdBot:
    def __init__(self, token: str, chat_id: str, approver_ids: set[int], call: Call | None = None):
        self._token = token
        self._chat_id = str(chat_id)
        self._approvers = frozenset(approver_ids)
        self._call = call or _telegram_call(token)

    def __repr__(self) -> str:
        return f"RnbdBot(chat={self._chat_id!r}, approvers={sorted(self._approvers)})"

    def send_request(self, db: Session, approval: ActionApproval) -> None:
        label = _ACTION_LABEL.get(approval.action, approval.action)
        text = f"[R&BD 승인 요청 #{approval.id}] {label}\n{approval.summary or ''}".rstrip()
        keyboard = [[{"text": "승인", "callback_data": f"ap:{approval.id}:y"},
                     {"text": "반려", "callback_data": f"ap:{approval.id}:n"}]]
        sent = self._call("sendMessage", {"chat_id": self._chat_id, "text": text,
                                          "reply_markup": {"inline_keyboard": keyboard}})
        approval.telegram_message_id = sent["message_id"]
        db.commit()

    def handle(self, db: Session, update: Mapping, executors: Mapping[str, ap.Executor], now: datetime) -> None:
        press = update.get("callback_query")
        if not press:
            return
        user = (press.get("from") or {}).get("id")
        chat = str(((press.get("message") or {}).get("chat") or {}).get("id"))
        if user not in self._approvers or chat != self._chat_id:
            log.warning("rnbd 승인 버튼: 허용되지 않은 사용자 %s 또는 채팅 %s", user, chat)
            self._answer(press, "승인 권한이 없습니다.")
            return
        match = _DATA.match(press.get("data") or "")
        if not match:
            self._answer(press, "알 수 없는 버튼입니다.")
            return
        approval_id, approve = int(match.group(1)), match.group(2) == "y"
        approval = db.get(ActionApproval, approval_id)
        message_id = press["message"].get("message_id")
        if approval is None or (approval.telegram_message_id is not None
                                and approval.telegram_message_id != message_id):
            self._answer(press, "이 메시지의 요청이 아닙니다.")
            return
        result = self._decide_and_run(db, approval_id, approve, f"telegram:{user}", executors, now)
        self._answer(press, result)
        self._call("editMessageText", {"chat_id": self._chat_id, "message_id": press["message"]["message_id"],
                                       "text": f"[R&BD 승인 요청 #{approval_id}] {result}"})

    def _decide_and_run(self, db: Session, approval_id: int, approve: bool, by: str,
                        executors: Mapping[str, ap.Executor], now: datetime) -> str:
        try:
            ap.decide(db, approval_id, approve=approve, by=by, now=now)
        except ap.NotPending:
            return "이미 처리된 요청입니다."
        if not approve:
            return "반려했습니다."
        try:
            ap.execute(db, approval_id, executors, now)
        except ap.NoExecutor:
            return "승인했지만 아직 실행 기능이 없습니다. 승인 상태로 남겨 둡니다."
        except Exception:
            log.exception("rnbd 승인 %s 실행 실패", approval_id)
            return "승인했지만 실행에 실패했습니다. 봇이 자동으로 다시 시도합니다."
        return "승인하고 실행했습니다."

    def _answer(self, press: Mapping, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": press.get("id"), "text": text})

    def poll_once(self, db: Session, offset: int, executors: Mapping[str, ap.Executor], now: datetime,
                  clock: Callable[[], datetime] | None = None) -> int:
        """clock 을 주면 업데이트마다 시각을 새로 잰다(긴 폴링 뒤의 결정 시각이 앞당겨지지 않게)."""
        updates = self._call("getUpdates", {"offset": offset, "timeout": _POLL_SECONDS,
                                            "allowed_updates": ["callback_query"]})
        for update in updates:
            offset = max(offset, update["update_id"] + 1)
            try:
                self.handle(db, update, executors, clock() if clock else now)
            except Exception:
                db.rollback()
                log.exception("rnbd 텔레그램 업데이트 %s 처리 실패", update.get("update_id"))
        return offset
