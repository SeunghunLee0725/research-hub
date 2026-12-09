"""R&BD AI 텔레그램 승인: 정한 승인자가 정한 채팅방에서 누른 버튼만 받는다."""
import pytest

from hub.db.rnbd import ActionApproval, Gate, Product
from hub.services import rnbd_approvals as ap
from hub.services.rnbd_telegram import RnbdBot, parse_approver_ids
from tests.conftest import NOW

BOT_TOKEN = "123456:rnbd-secret"
CHAT = "-1001"
APPROVER = 42


class FakeApi:
    def __init__(self, updates=None):
        self.calls, self.updates = [], updates or []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "sendMessage":
            return {"message_id": 777}
        if method == "getUpdates":
            return self.updates
        return True

    def methods(self):
        return [m for m, _ in self.calls]


def _bot(api):
    return RnbdBot(BOT_TOKEN, CHAT, {APPROVER}, call=api)


def _gate_approval(db):
    product = Product(slug="qlab-pro", name="Q-Lab Pro")
    db.add(product)
    db.commit()
    gate = Gate(product_id=product.id, code="G1")
    db.add(gate)
    db.commit()
    return gate, ap.request_gate_pass(db, gate.id, NOW)


def _press(approval_id, choice, user=APPROVER, chat=CHAT, update_id=10):
    return {"update_id": update_id, "callback_query": {
        "id": "cb1", "from": {"id": user}, "data": f"ap:{approval_id}:{choice}",
        "message": {"message_id": 777, "chat": {"id": int(chat)}}}}


def test_request_message_has_approve_and_reject_buttons(db):
    _, approval = _gate_approval(db)
    api = FakeApi()
    _bot(api).send_request(db, approval)

    method, params = api.calls[0]
    assert method == "sendMessage" and params["chat_id"] == CHAT
    assert "G1 통과" in params["text"]
    buttons = [b["callback_data"] for row in params["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons == [f"ap:{approval.id}:y", f"ap:{approval.id}:n"]
    assert db.get(ActionApproval, approval.id).telegram_message_id == 777


def test_approver_press_passes_the_gate(db):
    gate, approval = _gate_approval(db)
    api = FakeApi()
    _bot(api).handle(db, _press(approval.id, "y"), ap.default_executors(), NOW)

    db.expire_all()
    assert db.get(Gate, gate.id).status == "passed"
    assert db.get(ActionApproval, approval.id).decided_by == f"telegram:{APPROVER}"
    assert "answerCallbackQuery" in api.methods() and "editMessageText" in api.methods()


def test_reject_press_leaves_the_gate_open(db):
    gate, approval = _gate_approval(db)
    _bot(FakeApi()).handle(db, _press(approval.id, "n"), ap.default_executors(), NOW)
    db.expire_all()
    assert db.get(ActionApproval, approval.id).status == "rejected"
    assert db.get(Gate, gate.id).status == "open"


@pytest.mark.parametrize("user,chat", [(999, CHAT), (APPROVER, "-2002")])
def test_presses_from_others_or_elsewhere_change_nothing(db, user, chat):
    gate, approval = _gate_approval(db)
    api = FakeApi()
    _bot(api).handle(db, _press(approval.id, "y", user=user, chat=chat), ap.default_executors(), NOW)
    db.expire_all()
    assert db.get(ActionApproval, approval.id).status == "pending"
    assert db.get(Gate, gate.id).status == "open"
    assert api.methods() == ["answerCallbackQuery"]


def test_second_press_does_not_run_again(db):
    gate, approval = _gate_approval(db)
    bot, api = _bot(FakeApi()), None
    calls = []
    executors = {"gate_pass": lambda s, a: (calls.append(a.id), ap.default_executors()["gate_pass"](s, a))}
    bot.handle(db, _press(approval.id, "y"), executors, NOW)
    bot.handle(db, _press(approval.id, "y", update_id=11), executors, NOW)
    assert calls == [approval.id]


@pytest.mark.parametrize("data", ["ap:x:y", "ap:1:maybe", "rm -rf", "", None])
def test_malformed_button_data_is_ignored(db, data):
    _, approval = _gate_approval(db)
    update = _press(approval.id, "y")
    update["callback_query"]["data"] = data
    _bot(FakeApi()).handle(db, update, ap.default_executors(), NOW)
    assert db.get(ActionApproval, approval.id).status == "pending"


def test_messages_that_are_not_button_presses_are_ignored(db):
    api = FakeApi()
    _bot(api).handle(db, {"update_id": 1, "message": {"text": "/approve 1"}}, ap.default_executors(), NOW)
    assert api.calls == []


def test_poll_asks_only_for_button_presses_and_advances_the_offset(db):
    _, approval = _gate_approval(db)
    api = FakeApi(updates=[_press(approval.id, "n", update_id=5), _press(approval.id, "n", update_id=9)])
    offset = _bot(api).poll_once(db, 3, ap.default_executors(), NOW)
    method, params = api.calls[0]
    assert method == "getUpdates" and params["offset"] == 3
    assert params["allowed_updates"] == ["callback_query"]
    assert offset == 10


def test_bot_repr_hides_the_token():
    assert BOT_TOKEN not in repr(_bot(FakeApi()))


def test_approver_ids_parse_from_settings_text():
    assert parse_approver_ids("42, 7") == {42, 7}
    assert parse_approver_ids(None) == set()
    with pytest.raises(ValueError):
        parse_approver_ids("42,abc")


def test_bot_is_off_until_configured_and_refuses_to_start_without_approvers(settings):
    from hub.rnbd_bot_worker import bot_from
    assert bot_from(settings) is None
    no_approvers = settings.model_copy(update={"rnbd_telegram_bot_token": BOT_TOKEN, "rnbd_telegram_chat_id": CHAT})
    with pytest.raises(ValueError):
        bot_from(no_approvers)
    ready = no_approvers.model_copy(update={"rnbd_telegram_approver_ids": "42"})
    assert repr(bot_from(ready)) == "RnbdBot(chat='-1001', approvers=[42])"
    assert BOT_TOKEN not in repr(ready)


def test_cycle_expires_old_requests_sends_new_ones_once_and_reads_presses(db):
    from datetime import timedelta

    from hub.rnbd_bot_worker import cycle
    stale = ap.request(db, "mail_send", "rfq:old", {}, "오래된 요청", NOW - timedelta(days=4))
    _, fresh = _gate_approval(db)
    api = FakeApi()
    bot = _bot(api)

    offset = cycle(db, bot, 0, NOW)
    offset = cycle(db, bot, offset, NOW)

    assert db.get(ActionApproval, stale.id).status == "expired"
    sends = [p for m, p in api.calls if m == "sendMessage"]
    assert len(sends) == 1 and f"#{fresh.id}" in sends[0]["text"]
    assert api.methods().count("getUpdates") == 2


def test_a_press_must_come_from_the_request_own_message(db):
    gate, approval = _gate_approval(db)
    _bot(FakeApi()).send_request(db, approval)
    update = _press(approval.id, "y")
    update["callback_query"]["message"]["message_id"] = 555
    _bot(FakeApi()).handle(db, update, ap.default_executors(), NOW)
    db.expire_all()
    assert db.get(ActionApproval, approval.id).status == "pending"


def test_one_failing_send_does_not_block_others_or_the_poll(db):
    from hub.rnbd_bot_worker import cycle
    first = ap.request(db, "mail_send", "a", {}, "x" * 10, NOW)
    second = ap.request(db, "mail_send", "b", {}, "ok", NOW)

    class FailFirst(FakeApi):
        def __call__(self, method, params):
            if method == "sendMessage" and f"#{first.id}]" in params["text"]:
                self.calls.append((method, params))
                raise RuntimeError("Bad Request: message is too long")
            return super().__call__(method, params)

    api = FailFirst()
    cycle(db, _bot(api), 0, NOW)
    assert db.get(ActionApproval, second.id).telegram_message_id == 777
    assert "getUpdates" in api.methods()


def test_failed_execution_says_it_will_be_retried(db):
    gate, approval = _gate_approval(db)
    api = FakeApi()

    def boom(s, a):
        raise RuntimeError("down")
    _bot(api).handle(db, _press(approval.id, "y"), {"gate_pass": boom}, NOW)
    edits = [p["text"] for m, p in api.calls if m == "editMessageText"]
    assert edits and "자동으로 다시" in edits[0]


def test_bot_token_whitespace_is_stripped(settings):
    from hub.rnbd_bot_worker import bot_from
    bot = bot_from(settings.model_copy(update={"rnbd_telegram_bot_token": f" {BOT_TOKEN}\n",
                                               "rnbd_telegram_chat_id": CHAT,
                                               "rnbd_telegram_approver_ids": "42"}))
    assert bot is not None and bot._token == BOT_TOKEN
