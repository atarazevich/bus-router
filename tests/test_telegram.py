import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import bus, db, log, telegram
from app.main import create_app
from app.models import Message
from tests.conftest import BRIDGE, registered

BOT = "123456:BOT-SECRET-TOKEN"
CHAT = "4242"
BEARER = {"Authorization": f"Bearer {BRIDGE}"}


class FakeTelegram:
    """httpx.MockTransport for api.telegram.org. Set `fail` to make sendMessage error."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.fail: str | None = None
        self.fail_edit = False
        self.fail_react = False
        self.updates: list[object] = []  # getUpdates: the first call returns these; later calls fail
        # "create": createForumTopic refuses; "gone", "deleted": a topic send is refused;
        # "connect", "create-connect": a topic send, createForumTopic cannot reach Telegram
        self.fail_topic: str | None = None
        self.threads = 1000  # the last forum topic created

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{BOT}/")
        method = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content)
        self.calls.append((method, body))
        if method == "sendMessage" and self.fail == "connect":
            raise httpx.ConnectError(f"cannot reach {request.url}")
        if method == "sendMessage" and self.fail == "api":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
        if method == "getUpdates":
            if self.updates:
                result, self.updates = self.updates, []
                return httpx.Response(200, json={"ok": True, "result": result})
            return httpx.Response(500, json={"ok": False, "description": "stop"})
        if method == "setMessageReaction" and self.fail_react:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: REACTION_INVALID"})
        if method == "editMessageText" and self.fail_edit:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: message to edit not found"})
        if method == "createForumTopic":
            if self.fail_topic == "create-connect":
                raise httpx.ConnectError("cannot reach Telegram")
            if self.fail_topic == "create":
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: the chat is not a forum"})
            self.threads += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": self.threads,
                                                                    "name": body["name"], "icon_color": 1}})
        if method == "sendMessage" and "message_thread_id" in body and self.fail_topic == "connect":
            raise httpx.ConnectError("cannot reach Telegram")
        if method == "sendMessage" and "message_thread_id" in body and self.fail_topic == "gone":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: message thread not found"})
        if method == "sendMessage" and "message_thread_id" in body and self.fail_topic == "deleted":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: TOPIC_DELETED"})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 77, "chat": {"id": int(CHAT)}}})
        return httpx.Response(200, json={"ok": True, "result": True})


@pytest.fixture
def tg(monkeypatch: pytest.MonkeyPatch) -> FakeTelegram:
    fake = FakeTelegram()
    monkeypatch.setenv("ROUTER_TELEGRAM_BOT_TOKEN", BOT)
    monkeypatch.setenv("ROUTER_TELEGRAM_CHAT_ID", CHAT)
    monkeypatch.setenv("ROUTER_TELEGRAM_CHAT_ID", f" {CHAT}\n")  # stray whitespace is stripped
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(fake.handle), **kw))
    log.redact()
    return fake


def post_out(**body: object) -> str:
    with TestClient(create_app(background=False)) as c:
        r = c.post("/bus/out", headers=BEARER, json={"title": "Deploy <ok> & done", "description": "1 < 2"} | body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def tg_row(message_id: str) -> tuple[object, ...]:
    with db.connect() as conn:
        return tuple(conn.execute("SELECT tg_state, tg_message_id, tg_attempts, tg_next_at FROM messages"
                                  " WHERE id = ?", (message_id,)).fetchone())


ATLAS = f"{telegram.emoji('atlas', [])} atlas"  # not in the registry: by hash
DEPLOY = "<b>Deploy &lt;ok&gt; &amp; done</b>"


def test_send_formats_html_with_more_button(tg: FakeTelegram) -> None:
    mid = post_out(project="atlas", re="Ship <it>?", context="c")
    assert asyncio.run(telegram.send_due()) == 1
    [(method, body)] = tg.calls
    assert method == "sendMessage"
    assert body["chat_id"] == CHAT and body["parse_mode"] == "HTML"
    assert body["text"] == (f"{ATLAS} · ℹ️ For your information\n<b>Deploy &lt;ok&gt; &amp; done</b>\n"
                            "↩ <i>Ship &lt;it&gt;?</i>\n\n1 &lt; 2")
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "More", "callback_data": mid}]]}
    assert tg_row(mid)[:2] == ("sent", 77)
    assert asyncio.run(telegram.send_due()) == 0  # sent once
    tg.calls.clear()
    handle(press(mid))  # "More" keeps the same top lines
    assert tg.calls[0][1]["text"] == f"{body['text']}\n\nc"


def test_no_context_and_no_links_no_button(tg: FakeTelegram) -> None:
    post_out()
    asyncio.run(telegram.send_due())
    [(_, body)] = tg.calls
    assert "reply_markup" not in body
    assert body["text"] == "🧭 router · ℹ️ For your information\n<b>Deploy &lt;ok&gt; &amp; done</b>\n\n1 &lt; 2"


def msg(**fields: object) -> Message:
    base: dict[str, object] = {
        "id": "m1", "direction": "out", "project": "atlas", "text": None, "title": "T", "description": "D",
        "context": None, "drive_links": [], "created_at": "2026-11-06T13:05:00Z", "delivered_at": None,
        "read_at": None, "in_reply_to": None, "source_file": None, "drive_file": None, "kind": "info", "re": None,
        "url": None, "button": None, "drive_pending": True, "via": None}
    return Message.model_validate(base | fields, strict=False)


@pytest.mark.parametrize("kind, project, first, second", [
    ("info", "atlas", ATLAS, "ℹ️ For your information"),
    ("action", "atlas", ATLAS, "⚡ Action needed"),
    ("confirm", "atlas", ATLAS, "✋ Confirmation needed"),
    ("conflict", "atlas", ATLAS, "⚠️ Conflict"),
    ("not_delivered", "atlas", "🧭 router", "📭 Not delivered"),  # the Router's kinds: the Router is the source
    ("router", None, "🧭 router", "🧭 Router"),
    ("info", None, "🧭 router", "ℹ️ For your information"),  # no project: the Router
    ("reply", "atlas", ATLAS, "ℹ️ For your information"),  # the old kind
])
def test_card_of_each_kind(kind: str, project: str | None, first: str, second: str) -> None:
    m = msg(kind=kind, project=project, re="Is <b> ok?", title="A & B")
    top = telegram.header(m, None, [])
    assert top == f"{first} · {second}\n<b>A &amp; B</b>\n↩ <i>Is &lt;b&gt; ok?</i>"  # preview: the first two lines
    assert telegram.card(m, top) == f"{top}\n\nD"


def test_re_line_present_absent_and_fallback() -> None:
    assert telegram.header(msg(re="Mine"), "the original", []).endswith("\n↩ <i>Mine</i>")  # re wins
    assert telegram.header(msg(), None, []) == f"{ATLAS} · ℹ️ For your information\n<b>T</b>"  # neither: no line
    assert telegram.header(msg(re=""), None, []).count("\n") == 1
    assert telegram.header(msg(), " short\n  one ", []).endswith("\n↩ <i>short one</i>")
    words = "Please deploy the bridge to the Mac and then check that the channel says hello again after it"
    assert len(words) > 80
    line = telegram.header(msg(), words, []).rsplit("\n", 1)[1]
    assert line == "↩ <i>Please deploy the bridge to the Mac and then check that the channel says hello…</i>"
    assert telegram.gist("x" * 100) == "x" * 80 + "…"  # one long word: cut at 80
    assert telegram.gist("a" * 80) == "a" * 80


def test_fallback_comes_from_the_message_replied_to(tg: FakeTelegram) -> None:
    from tests.test_bus import put
    mid = put("Please deploy the bridge to the Mac and then check that the channel says hello again", "atlas")
    post_out(in_reply_to=mid)
    post_out(in_reply_to=mid, re="Deploy the bridge")
    post_out(in_reply_to=mid, re="  ")  # blank: the fallback
    post_out(in_reply_to=mid, re="Deploy\nthe bridge")
    asyncio.run(telegram.send_due())
    first, second, blank, newline = (c[1]["text"] for c in tg.calls)
    assert isinstance(blank, str) and isinstance(newline, str)
    assert blank.split("\n\n")[0] == first.split("\n\n")[0]
    assert newline.split("\n")[2] == "↩ <i>Deploy the bridge</i>"
    assert isinstance(first, str) and isinstance(second, str)
    assert first.startswith(f"{ATLAS} · ℹ️ For your information\n{DEPLOY}\n↩ <i>Please deploy the bridge to the"
                            " Mac and then check that the channel says hello…</i>\n\n")
    assert "↩ <i>Deploy the bridge</i>" in second


def test_palette_by_registry_position_then_stable_hash() -> None:
    assert len(set(telegram.PALETTE)) == 12
    assert not set(telegram.PALETTE) & {"ℹ️", "⚡", "✋", "⚠️", "📭", "🧭", "↩"}
    names = [f"p{i}" for i in range(14)]
    assert [telegram.emoji(n, names) for n in names] == [*telegram.PALETTE, *telegram.PALETTE[:2]]
    # Not in the registry: sha256 of the name, the same in every process (Python's hash() is salted).
    assert [telegram.emoji(n, []) for n in ("router", "atlas", "comet", "beacon-app")] == ["🚀", "🐳", "🦉", "🐳"]


def test_card_uses_the_registry_position(tg: FakeTelegram) -> None:
    registered("router", "atlas")
    post_out(project="atlas")
    asyncio.run(telegram.send_due())
    assert tg.calls[0][1]["text"].startswith(f"{telegram.PALETTE[1]} atlas · ")


def test_failed_send_retries_1_5_25_then_stops(tg: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    mid = post_out()
    tg.fail = "connect"
    at = datetime.now(UTC)
    for attempt, minutes in enumerate((1, 5, 25), start=1):
        asyncio.run(telegram.send_due(at))
        state, _, attempts, next_at = tg_row(mid)
        assert (state, attempts, next_at) == ("pending", attempt, db.iso(at + timedelta(minutes=minutes)))
        assert asyncio.run(telegram.send_due(at + timedelta(minutes=minutes) - timedelta(seconds=1))) == 0
        at += timedelta(minutes=minutes)
    asyncio.run(telegram.send_due(at))
    assert tg_row(mid)[0] == "failed" and tg_row(mid)[2] == 4
    assert len([c for c in tg.calls if c[0] == "sendMessage"]) == 4
    assert BOT not in caplog.text and "BOT-SECRET" not in caplog.text
    assert "<bot-token>" in caplog.text  # the error was logged, scrubbed
    with db.connect() as conn:  # never lost: still stored
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE id = ?", (mid,)).fetchone()[0] == 1


def test_api_error_counts_as_failure(tg: FakeTelegram) -> None:
    mid = post_out()
    tg.fail = "api"
    asyncio.run(telegram.send_due())
    assert tg_row(mid)[0] == "pending" and tg_row(mid)[2] == 1


def press(message_id: str, chat: int = int(CHAT)) -> telegram.Update:
    return telegram.Update.model_validate({"update_id": 1, "callback_query": {
        "id": "cb1", "data": message_id, "message": {"message_id": 77, "chat": {"id": chat}, "text": "x"},
        "from": {"id": chat}}})


def handle(update: telegram.Update) -> None:
    async def run() -> None:
        async with httpx.AsyncClient() as http:
            await telegram.handle_update(http, update)
    asyncio.run(run())


def test_more_button_edits_in_place(tg: FakeTelegram) -> None:
    mid = post_out(context="Why: a & b", drive_links=["https://drive.google.com/file/d/1"])
    handle(press(mid))
    (edit, body), (answer, ack) = tg.calls
    assert edit == "editMessageText" and answer == "answerCallbackQuery" and ack == {"callback_query_id": "cb1"}
    assert (body["chat_id"], body["message_id"], body["parse_mode"]) == (int(CHAT), 77, "HTML")
    assert body["text"] == (f"🧭 router · ℹ️ For your information\n{DEPLOY}\n\n1 &lt; 2\n\n"
                            "Why: a &amp; b\n\nhttps://drive.google.com/file/d/1")
    assert "reply_markup" not in body


def test_context_is_truncated_to_4096_without_cutting_entities(tg: FakeTelegram) -> None:
    mid = post_out(context="&" * 20000)
    handle(press(mid))
    text = tg.calls[0][1]["text"]
    assert isinstance(text, str) and len(text) <= 4096
    assert text.endswith(telegram.TRUNCATED)
    assert text.removesuffix(telegram.TRUNCATED).endswith("&amp;")


def test_presses_from_other_chats_are_ignored(tg: FakeTelegram) -> None:
    handle(press(post_out(), chat=999))
    assert tg.calls == []


def test_skipped_without_chat_id(tg: FakeTelegram, monkeypatch: pytest.MonkeyPatch,
                                 caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("ROUTER_TELEGRAM_CHAT_ID")
    caplog.set_level(logging.INFO)
    mid = post_out()
    assert tg_row(mid)[0] == "skipped"
    assert asyncio.run(telegram.send_due()) == 0 and tg.calls == []
    assert caplog.text.count('"telegram.skipped"') == 1


def test_recording_failure_does_not_resend(tg: FakeTelegram, monkeypatch: pytest.MonkeyPatch,
                                           caplog: pytest.LogCaptureFixture) -> None:
    mid = post_out()

    def broken(message_id: str, tg_message_id: int, tg_chat_id: int | None) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(telegram, "_sent", broken)
    monkeypatch.setattr(telegram, "_accepted", set())
    caplog.set_level(logging.INFO)
    assert asyncio.run(telegram.send_due()) == 1
    assert asyncio.run(telegram.send_due()) == 0
    assert len(tg.calls) == 1
    assert tg_row(mid)[2] == 0 and '"recorded": false' in caplog.text


def test_press_is_answered_even_when_edit_fails(tg: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    tg.fail_edit = True
    caplog.set_level(logging.INFO)
    handle(press(post_out(context="c")))  # logged, not raised: nothing is lost
    assert [c[0] for c in tg.calls] == ["editMessageText", "answerCallbackQuery"]
    assert '"telegram.edit"' in caplog.text


def test_router_note_is_an_out_message_with_a_card(tg: FakeTelegram) -> None:
    asyncio.run(bus.note("Create last/<router>.md", "It is missing."))
    with db.connect() as conn:
        [m] = [db.to_message(r) for r in conn.execute("SELECT * FROM messages")]
    assert (m.direction, m.kind, m.project, m.drive_pending) == ("out", "router", None, True)
    asyncio.run(telegram.send_due())
    [(_, body)] = tg.calls
    assert body["text"] == "🧭 router · 🧭 Router\n<b>Create last/&lt;router&gt;.md</b>\n\nIt is missing."
    assert "reply_markup" not in body


def test_action_card_has_a_url_button_and_more_next_to_it(tg: FakeTelegram) -> None:
    url = "https://drive.google.com/drive/folders/x?a=1&b=2"
    mid = post_out(kind="action", url=url, button="Open folder", context="has context: More next to the url")
    bare = post_out(kind="action", url="https://x.test", description=None, title="Approve <it>")
    assert asyncio.run(telegram.send_due()) == 2
    (_, first), (_, second) = tg.calls
    assert first["text"] == f"🧭 router · ⚡ Action needed\n{DEPLOY}\n\n1 &lt; 2"
    assert first["reply_markup"] == {"inline_keyboard": [[
        {"text": "Open folder", "url": url}, {"text": "More", "callback_data": mid}]]}
    assert second["text"] == "🧭 router · ⚡ Action needed\n<b>Approve &lt;it&gt;</b>"  # no description
    assert second["reply_markup"] == {"inline_keyboard": [[{"text": "Open", "url": "https://x.test"}]]}
    assert tg_row(mid)[:2] == ("sent", 77) and tg_row(bare)[0] == "sent"
    tg.calls.clear()
    handle(press(mid))  # expanded, the action keeps its URL button
    body = tg.calls[0][1]
    assert body["text"] == f"{first['text']}\n\nhas context: More next to the url"
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Open folder", "url": url}]]}


def test_reply_keeps_the_context_flow_next_to_actions(tg: FakeTelegram) -> None:
    post_out(kind="action", url="https://x.test")
    mid = post_out(context="Why")
    asyncio.run(telegram.send_due())
    assert tg.calls[1][1]["reply_markup"] == {"inline_keyboard": [[{"text": "More", "callback_data": mid}]]}
    tg.calls.clear()
    handle(press(mid))
    assert [c[0] for c in tg.calls] == ["editMessageText", "answerCallbackQuery"]
    assert tg.calls[0][1]["text"].endswith("\n\nWhy")


def test_description_is_trimmed_to_four_lines() -> None:
    assert telegram.short("a\nb\nc\nd") == ("a\nb\nc\nd", False)
    assert telegram.short("\na\nb\nc\nd\n\n") == ("a\nb\nc\nd", False)  # outer blank lines are not lines
    assert telegram.short("a\nb\nc\nd\ne\nf") == ("a\nb\nc\nd", True)  # whole lines left out: no "…"
    long = " ".join(["word"] * 60)  # 299 characters: two lines
    assert telegram.short(f"{long}\nb\nc") == (f"{long}\nb\nc", False)
    text, trimmed = telegram.short(f"a\nb\n{long}\nd")  # the long line fills the last two: d does not fit
    assert (text, trimmed) == (f"a\nb\n{long}", True)
    text, trimmed = telegram.short(f"a\nb\nc\n{long}")  # one line left: cut at a word within 200
    assert trimmed and text.startswith("a\nb\nc\nword word") and text.endswith("word…")
    assert len(text.split("\n")[3]) <= 201 and "wor…" not in text
    assert telegram.short("x" * 900) == ("x" * 800 + "…", True)  # one long word: cut at 4 * 200


@pytest.mark.parametrize("fields, shown", [
    ({}, False),
    ({"context": "c"}, True),
    ({"drive_links": ["https://drive.google.com/file/d/1"]}, True),
    ({"description": "1\n2\n3\n4"}, False),
    ({"description": "1\n2\n3\n4\n5"}, True),
    ({"description": "x " * 450}, True),
    ({"description": None, "kind": "action", "url": "https://x.test", "button": "Open"}, False),
])
def test_more_is_shown_only_when_there_is_more(fields: dict[str, object], shown: bool) -> None:
    markup = telegram.buttons(msg(**fields))
    row = markup["inline_keyboard"][0] if isinstance(markup, dict) else []
    assert isinstance(row, list)
    assert ({"text": "More", "callback_data": "m1"} in row) is shown


def test_expanded_card_keeps_the_top_lines_and_shows_everything() -> None:
    m = msg(re="Ship?", description="1\n2\n3\n4\n5\n6", context="Why", drive_links=["u1", "u2"])
    top = telegram.header(m, None, [])
    assert telegram.card(m, top) == f"{top}\n\n1\n2\n3\n4"
    assert telegram.expanded(m, top) == f"{top}\n\n1\n2\n3\n4\n5\n6\n\nWhy\n\nu1\nu2"


def test_old_context_button_still_expands(tg: FakeTelegram) -> None:
    """An older card has a "Context" button whose callback data is the message id, like "More"."""
    mid = post_out(project="atlas", context="Why")
    old_card = telegram.Update.model_validate({"update_id": 9, "callback_query": {
        "id": "cb9", "data": mid, "message": {"message_id": 5, "chat": {"id": int(CHAT)}, "text": "old",
                                              "reply_markup": {"inline_keyboard": [[
                                                  {"text": "Context", "callback_data": mid}]]}}}})
    handle(old_card)
    (edit, body), (answer, _) = tg.calls
    assert (edit, answer, body["message_id"]) == ("editMessageText", "answerCallbackQuery", 5)
    assert body["text"] == f"{ATLAS} · ℹ️ For your information\n{DEPLOY}\n\n1 &lt; 2\n\nWhy"


# Answers from the owner.

def ins() -> list[tuple[object, ...]]:
    with db.connect() as conn:
        return [tuple(r) for r in conn.execute("SELECT project, text, in_reply_to, via FROM messages"
                                                " WHERE direction = 'in' ORDER BY rowid")]


def choose(message_id: str, choice: str, update_id: int = 2, tg_id: int = 77,
           expanded: bool = False) -> telegram.Update:
    """A Yes/No press on the card as Telegram shows it: More in its keyboard unless it was expanded."""
    row = [{"text": "Yes", "callback_data": f"{message_id}:yes"}, {"text": "No", "callback_data": f"{message_id}:no"}]
    keyboard = [row] if expanded else [row, [{"text": "More", "callback_data": message_id}]]
    return telegram.Update.model_validate({"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "data": f"{message_id}:{choice}",
        "message": {"message_id": tg_id, "chat": {"id": int(CHAT)}, "from": {"id": 1, "is_bot": True},
                    "reply_markup": {"inline_keyboard": keyboard}}}})


def text(body: str | None, reply_to: int | None = None, message_id: int = 500, chat: int = int(CHAT),
         bot: bool = True, update_id: int = 3) -> telegram.Update:
    message: dict[str, object] = {"message_id": message_id, "chat": {"id": chat}, "from": {"id": 9, "is_bot": False}}
    if body is not None:
        message["text"] = body
    else:
        message["photo"] = [{"file_id": "p"}]
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "chat": {"id": chat}, "from": {"id": 1, "is_bot": bot},
                                       "text": "the card"}
    return telegram.Update.model_validate({"update_id": update_id, "message": message})


def sent_card(**body: object) -> str:
    """An out message, sent: its card is Telegram message 77."""
    mid = post_out(**body)
    asyncio.run(telegram.send_due())
    return mid


YES_NO = [{"text": "Yes", "callback_data": "m1:yes"}, {"text": "No", "callback_data": "m1:no"}]


def test_confirm_card_has_yes_no_with_more_below() -> None:
    assert telegram.buttons(msg(kind="confirm", context="c")) == {"inline_keyboard": [
        YES_NO, [{"text": "More", "callback_data": "m1"}]]}
    assert telegram.buttons(msg(kind="confirm")) == {"inline_keyboard": [YES_NO]}
    assert telegram.buttons(msg(kind="confirm"), "yes") is None  # answered: the row is gone
    assert telegram.buttons(msg(kind="confirm", context="c"), full=True) == {"inline_keyboard": [YES_NO]}
    assert telegram.buttons(msg(kind="conflict")) is None


def test_press_stores_the_answer_and_edits_the_card(tg: FakeTelegram, client: TestClient) -> None:
    mid = sent_card(project="atlas", kind="confirm", context="Why")
    assert tg.calls[0][1]["reply_markup"] == {"inline_keyboard": [
        [{"text": "Yes", "callback_data": f"{mid}:yes"}, {"text": "No", "callback_data": f"{mid}:no"}],
        [{"text": "More", "callback_data": mid}]]}
    tg.calls.clear()
    handle(choose(mid, "yes"))
    assert ins() == [("atlas", "Yes", mid, "telegram")]
    (edit, body), (answer, ack) = tg.calls
    assert (edit, answer, ack) == ("editMessageText", "answerCallbackQuery", {"callback_query_id": "cb2"})
    assert body["message_id"] == 77
    assert body["text"] == (f"{ATLAS} · ✋ Confirmation needed\n{DEPLOY}\n✅ You answered: Yes\n\n1 &lt; 2")
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "More", "callback_data": mid}]]}
    [m] = client.get("/bus/in", headers=BEARER).json()["messages"]
    assert (m["text"], m["in_reply_to"], m["answer_to"], m["via"], m["source_file"]) == (
        "Yes", mid, "Deploy <ok> & done", "telegram", None)
    tg.calls.clear()
    handle(press(mid))  # More on the answered card: the choice stays, no Yes/No
    body = tg.calls[0][1]
    assert body["text"] == f"{ATLAS} · ✋ Confirmation needed\n{DEPLOY}\n✅ You answered: Yes\n\n1 &lt; 2\n\nWhy"
    assert "reply_markup" not in body


def test_second_press_is_already_answered(tg: FakeTelegram) -> None:
    mid = sent_card(kind="confirm")
    handle(choose(mid, "no"))
    assert tg.calls[1][1]["text"].endswith("❌ You answered: No\n\n1 &lt; 2")
    assert "reply_markup" not in tg.calls[1][1]
    final = tg.calls[1][1]
    tg.calls.clear()
    handle(choose(mid, "yes", update_id=4))
    handle(choose(mid, "no", update_id=2))  # a re-delivered update
    assert ins() == [("router", "No", mid, "telegram")]  # no project on the card: router
    assert tg.calls == [("editMessageText", final),  # edited again to its final form, the choice unchanged
                        ("answerCallbackQuery", {"callback_query_id": "cb4", "text": "Already answered"}),
                        ("editMessageText", final),
                        ("answerCallbackQuery", {"callback_query_id": "cb2", "text": "Already answered"})]


def test_a_failed_card_edit_is_fixed_by_the_next_press(tg: FakeTelegram) -> None:
    mid = sent_card(kind="confirm")
    tg.calls.clear()
    tg.fail_edit = True
    handle(choose(mid, "yes"))
    assert ins() == [("router", "Yes", mid, "telegram")]  # stored though the card still shows Yes/No
    tg.fail_edit = False
    tg.calls.clear()
    handle(choose(mid, "no", update_id=3))
    (edit, body), (_, ack) = tg.calls
    assert edit == "editMessageText" and body["text"].endswith("✅ You answered: Yes\n\n1 &lt; 2")
    assert "reply_markup" not in body and ack["text"] == "Already answered"
    assert len(ins()) == 1


def test_press_on_an_expanded_card_keeps_it_expanded(tg: FakeTelegram) -> None:
    mid = sent_card(kind="confirm", context="Why")
    tg.calls.clear()
    handle(choose(mid, "yes", expanded=True))
    body = tg.calls[0][1]
    assert body["text"].endswith("✅ You answered: Yes\n\n1 &lt; 2\n\nWhy") and "reply_markup" not in body


def test_more_on_an_unanswered_confirm_keeps_yes_no(tg: FakeTelegram) -> None:
    mid = sent_card(kind="confirm", context="Why")
    tg.calls.clear()
    handle(press(mid))
    assert tg.calls[0][1]["reply_markup"] == {"inline_keyboard": [
        [{"text": "Yes", "callback_data": f"{mid}:yes"}, {"text": "No", "callback_data": f"{mid}:no"}]]}


def test_press_on_an_unknown_card_goes_to_router_once(tg: FakeTelegram) -> None:
    handle(choose("01UNKNOWN", "yes", tg_id=12))
    handle(choose("01UNKNOWN", "yes", update_id=5, tg_id=12))
    assert ins() == [("router", "[answer to an unknown card] Yes", None, "telegram")]
    assert [c[0] for c in tg.calls] == ["answerCallbackQuery", "answerCallbackQuery"]
    assert tg.calls[1][1]["text"] == "Already answered"


def test_reply_to_a_card_goes_to_its_project(tg: FakeTelegram) -> None:
    mid = sent_card(project="atlas")
    tg.calls.clear()
    handle(text("Not today", reply_to=77))
    assert ins() == [("atlas", "Not today", mid, "telegram")]
    assert tg.calls == [("setMessageReaction", {"chat_id": int(CHAT), "message_id": 500,
                                                "reaction": [{"type": "emoji", "emoji": "👀"}]})]


def test_plain_text_and_unknown_cards_go_to_router(tg: FakeTelegram) -> None:
    handle(text("Hi router", message_id=501))
    handle(text("Fine", reply_to=12, message_id=502))  # a card the database does not know
    handle(text("Me again", reply_to=501, message_id=503, bot=False))  # a reply to the owner's own message is plain text
    assert ins() == [("router", "Hi router", None, "telegram"),
                     ("router", "[answer to an unknown card] Fine", None, "telegram"),
                     ("router", "Me again", None, "telegram")]
    assert [c[0] for c in tg.calls] == ["setMessageReaction"] * 3


def test_redelivered_message_is_stored_once(tg: FakeTelegram) -> None:
    handle(text("Once"))
    handle(text("Once", update_id=9))
    assert ins() == [("router", "Once", None, "telegram")]
    assert len(tg.calls) == 1


def test_failed_reaction_is_ignored(tg: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    tg.fail_react = True
    caplog.set_level(logging.INFO)
    handle(text("Still stored"))
    assert ins() == [("router", "Still stored", None, "telegram")]
    assert '"telegram.react"' in caplog.text and BOT not in caplog.text


def test_only_text_from_his_chat(tg: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    handle(text("Secret words", chat=999))
    handle(press("x:yes", chat=999))
    handle(text(None))  # a photo
    handle(text("/start", message_id=600))
    assert ins() == []
    assert tg.calls == [("sendMessage", {"chat_id": int(CHAT), "text": "Only text reaches the projects.",
                                         "reply_parameters": {"message_id": 500}})]
    assert caplog.text.count('"telegram.other_chat"') == 2 and "Secret words" not in caplog.text
    assert caplog.text.count('"chat_id": 999') == 2
    handle(telegram.Update.model_validate({"update_id": 2, "message": {
        "message_id": 1, "chat": {"id": -100123, "type": "supergroup", "title": "Projects"}, "text": "Hidden"}}))
    assert '"chat_id": -100123, "chat_type": "supergroup", "title": "Projects"' in caplog.text and "Hidden" not in caplog.text


def test_poller_retries_a_failed_update_then_skips_it_with_a_note(
        tg: FakeTelegram, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    update = text("Lost?").model_dump(by_alias=True, exclude_none=True)
    tg.updates = [update]
    fetched: list[object] = []
    real_call = telegram.call

    async def call(http: httpx.AsyncClient, method: str, payload: dict[str, object]) -> object:
        if method == "getUpdates":
            fetched.append(payload.get("offset"))
            tg.updates = tg.updates or ([update] if len(fetched) < 6 else [])
        return await real_call(http, method, payload)  # type: ignore[arg-type]

    def broken(text: str, card_tg_id: int | None, tg_message_id: int, tg_chat_id: int | None,
               thread_id: int | None) -> str | None:
        raise sqlite3.OperationalError("database is locked")

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await real_sleep(10 if seconds == 5 else 0)  # 5: the poll error once no update is left; wait for the timeout

    monkeypatch.setattr(telegram, "call", call)
    monkeypatch.setattr(telegram, "_reply", broken)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    caplog.set_level(logging.INFO)

    async def run() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(telegram.poller(), 1)

    asyncio.run(run())
    assert fetched[:6] == [None, None, None, None, None, 4]  # not confirmed until the fifth failure skips it
    assert sleeps[:4] == [2.0, 4.0, 6.0, 8.0]
    assert caplog.text.count('"telegram.update_error"') == 5 and '"telegram.update_skipped"' in caplog.text
    with db.connect() as conn:
        [m] = [db.to_message(r) for r in conn.execute("SELECT * FROM messages")]
    assert (m.direction, m.kind, m.title) == ("out", "router",
                                              "A Telegram message could not be stored: OperationalError")
    assert "Lost?" not in caplog.text


def test_poller_asks_for_messages_and_presses(tg: FakeTelegram) -> None:
    tg.updates = [text("From the poller").model_dump(by_alias=True, exclude_none=True)]

    async def run() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(telegram.poller(), 1)

    asyncio.run(run())
    first = tg.calls[0]
    assert first[0] == "getUpdates" and first[1]["allowed_updates"] == ["message", "callback_query"]
    assert ins() == [("router", "From the poller", None, "telegram")]


# One group with a topic per project.

GROUP = -1001234


@pytest.fixture
def group(tg: FakeTelegram, monkeypatch: pytest.MonkeyPatch) -> FakeTelegram:
    monkeypatch.setenv("ROUTER_TELEGRAM_GROUP_ID", f" {GROUP}\n")
    return tg


def sends(tg: FakeTelegram) -> list[tuple[object, object]]:
    """Each sendMessage as (chat, thread)."""
    return [(b["chat_id"], b.get("message_thread_id")) for m, b in tg.calls if m == "sendMessage"]


def chat_of(message_id: str) -> object:
    with db.connect() as conn:
        return conn.execute("SELECT tg_chat_id FROM messages WHERE id = ?", (message_id,)).fetchone()[0]


def in_topic(body: str | None, thread: int | None, reply_to: int | None = None, message_id: int = 800,
             sender: int = int(CHAT), update_id: int = 20) -> telegram.Update:
    """A message in the group: in a topic Telegram marks it a reply to the topic's root (the thread id); without a
    thread it is in General. reply_to: a real reply to that message, a card of the bot."""
    message: dict[str, object] = {"message_id": message_id, "chat": {"id": GROUP, "type": "supergroup", "title": "P"},
                                  "from": {"id": sender, "is_bot": False}}
    if body is not None:
        message["text"] = body
    if thread is not None:
        message |= {"message_thread_id": thread, "is_topic_message": True}
        root = {"message_id": thread, "chat": {"id": GROUP}, "from": {"id": 1, "is_bot": True}}
        message["reply_to_message"] = root
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": reply_to, "chat": {"id": GROUP},
                                       "from": {"id": 1, "is_bot": True}, "text": "the card"}
    return telegram.Update.model_validate({"update_id": update_id, "message": message})


def test_each_project_gets_its_own_topic_and_the_router_keeps_the_private_chat(group: FakeTelegram) -> None:
    mega = post_out(project="delta")
    ember = post_out(project="ember")
    again = post_out(project="delta")
    none = post_out()
    own = post_out(project="router")
    asyncio.run(bus.note("Router note", "x"))
    assert asyncio.run(telegram.send_due()) == 6
    creates = [b for m, b in group.calls if m == "createForumTopic"]
    assert creates == [{"chat_id": GROUP, "name": "delta"}, {"chat_id": GROUP, "name": "ember"}]
    assert sends(group) == [(GROUP, 1001), (GROUP, 1002), (GROUP, 1001), (CHAT, None), (CHAT, None), (CHAT, None)]
    assert [chat_of(m) for m in (mega, ember, again, none, own)] == [GROUP, GROUP, GROUP, None, None]
    with db.connect() as conn:
        assert sorted(tuple(r) for r in conn.execute("SELECT * FROM topics")) == [
            (GROUP, "delta", 1001), (GROUP, "ember", 1002)]


def test_the_routers_kinds_go_to_the_private_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    assert telegram.topic_project(msg(project="delta")) is None  # no group: the private chat
    monkeypatch.setenv("ROUTER_TELEGRAM_GROUP_ID", str(GROUP))
    assert telegram.topic_project(msg(kind="not_delivered", project="delta")) is None
    assert telegram.topic_project(msg(kind="router", project="delta")) is None
    assert telegram.topic_project(msg(project="router")) is None
    assert telegram.topic_project(msg(project=None)) is None
    assert telegram.topic_project(msg(project="delta")) == "delta"


def test_text_in_a_topic_goes_to_its_project_and_the_private_chat_to_router(group: FakeTelegram) -> None:
    sent_card(project="delta")
    group.calls.clear()
    handle(in_topic("Ship it", 1001))
    handle(in_topic("In General", None, message_id=801))
    handle(in_topic("A topic I made", 4444, message_id=802))
    handle(text("To the router", message_id=800))  # the same Telegram id as the first, in the other chat
    assert ins() == [("delta", "Ship it", None, "telegram"), ("router", "In General", None, "telegram"),
                     ("router", "A topic I made", None, "telegram"), ("router", "To the router", None, "telegram")]
    reactions = [(b["chat_id"], b["message_id"]) for m, b in group.calls if m == "setMessageReaction"]
    assert reactions == [(GROUP, 800), (GROUP, 801), (GROUP, 802), (int(CHAT), 800)]
    handle(in_topic("Ship it", 1001, update_id=21))  # re-delivered: stored once
    assert len(ins()) == 4


def test_reply_and_press_on_a_topic_card_find_the_card_by_its_chat(group: FakeTelegram) -> None:
    private = sent_card(kind="confirm")  # card 77 in the private chat
    topic = sent_card(project="delta", kind="confirm")  # card 77 in the group
    handle(in_topic("Not yet", 1001, reply_to=77))
    handle(text("Later", reply_to=77, message_id=900))
    assert ins() == [("delta", "Not yet", topic, "telegram"), ("router", "Later", private, "telegram")]
    group.calls.clear()
    press_in_topic = telegram.Update.model_validate({"update_id": 30, "callback_query": {
        "id": "cb30", "data": f"{topic}:yes", "from": {"id": int(CHAT)},
        "message": {"message_id": 77, "chat": {"id": GROUP}, "from": {"id": 1, "is_bot": True},
                    "message_thread_id": 1001, "is_topic_message": True}}})
    handle(press_in_topic)
    assert ins()[-1] == ("delta", "Yes", topic, "telegram")
    (edit, body), (answer, _) = group.calls
    assert (edit, answer, body["chat_id"], body["message_id"]) == ("editMessageText", "answerCallbackQuery", GROUP, 77)


def test_photo_in_a_topic_gets_the_notice_there(group: FakeTelegram) -> None:
    handle(in_topic(None, 1001))
    assert group.calls == [("sendMessage", {"chat_id": GROUP, "text": telegram.ONLY_TEXT,
                                            "reply_parameters": {"message_id": 800}, "message_thread_id": 1001})]


def test_others_in_the_group_are_ignored(group: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    mid = sent_card(project="delta", kind="confirm")
    group.calls.clear()
    handle(in_topic("Someone else", 1001, sender=555))
    handle(telegram.Update.model_validate({"update_id": 31, "callback_query": {
        "id": "cb31", "data": f"{mid}:yes", "from": {"id": 555},
        "message": {"message_id": 77, "chat": {"id": GROUP}, "from": {"id": 1, "is_bot": True}}}}))
    assert ins() == [] and group.calls == []
    assert caplog.text.count('"telegram.other_chat"') == 2 and "Someone else" not in caplog.text
    assert caplog.text.count('"sender_id": 555') == 2


def test_a_failed_topic_falls_back_to_the_private_chat(group: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    group.fail_topic = "create"
    first = post_out(project="delta")
    assert asyncio.run(telegram.send_due()) == 1
    assert sends(group) == [(CHAT, None)] and tg_row(first)[:2] == ("sent", 77) and chat_of(first) is None
    assert '"telegram.topic_failed"' in caplog.text and BOT not in caplog.text
    group.fail_topic = None
    group.calls.clear()
    post_out(project="delta")
    asyncio.run(telegram.send_due())
    assert sends(group) == [(GROUP, 1001)]
    group.fail_topic = "gone"  # the topic was deleted: forgotten, the card goes to the private chat
    group.calls.clear()
    gone = post_out(project="delta")
    asyncio.run(telegram.send_due())
    assert sends(group) == [(GROUP, 1001), (CHAT, None)] and tg_row(gone)[0] == "sent"
    assert '"telegram.topic_forgotten"' in caplog.text
    group.fail_topic = None
    group.calls.clear()
    post_out(project="delta")
    asyncio.run(telegram.send_due())
    assert [m for m, _ in group.calls] == ["createForumTopic", "sendMessage"] and sends(group) == [(GROUP, 1002)]


def test_without_the_group_a_group_message_is_another_chat(tg: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    handle(in_topic("Hidden", 1001))
    assert ins() == [] and tg.calls == [] and '"telegram.other_chat"' in caplog.text


def test_an_old_database_moves_to_the_index_per_chat(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> None:
    path = f"{tmp_path}/old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE messages (id TEXT PRIMARY KEY, direction TEXT NOT NULL, project TEXT, text TEXT, title TEXT,
            description TEXT, context TEXT, drive_links TEXT NOT NULL, created_at TEXT NOT NULL, delivered_at TEXT,
            read_at TEXT, in_reply_to TEXT REFERENCES messages(id), tg_state TEXT, tg_message_id INTEGER,
            tg_attempts INTEGER NOT NULL DEFAULT 0, tg_next_at TEXT, via TEXT, kind TEXT);
        CREATE UNIQUE INDEX messages_tg_in ON messages (tg_message_id) WHERE direction = 'in' AND tg_message_id IS NOT NULL;
        INSERT INTO messages (id, direction, project, title, drive_links, created_at, tg_state, tg_message_id, kind)
            VALUES ('card', 'out', 'atlas', 'Old card', '[]', '2026-11-01T00:00:00.000Z', 'sent', 77, 'info');
        INSERT INTO messages (id, direction, project, text, drive_links, created_at, tg_message_id, via)
            VALUES ('old_in', 'in', 'router', 'Hi', '[]', '2026-11-01T00:00:01.000Z', 500, 'telegram');
    """)
    old.commit()
    old.close()
    monkeypatch.setenv("ROUTER_DB", path)
    db.init()
    db.init()
    with db.connect() as conn:
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "messages_tg_in" not in indexes and "messages_tg_in_chat" in indexes
        assert telegram.insert_in(conn, "Hi", "router", None, 500) is None  # the old row still counts
        assert telegram.insert_in(conn, "Hi", "delta", None, 500, GROUP) is not None  # another chat
    assert telegram._reply("Answer", 77, 501) is not None  # the old card, from the private chat
    with db.connect() as conn:
        row = conn.execute("SELECT project, in_reply_to FROM messages WHERE tg_message_id = 501").fetchone()
    assert tuple(row) == ("atlas", "card")


def test_a_deleted_topic_is_forgotten(group: FakeTelegram, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    sent_card(project="delta")
    group.fail_topic = "deleted"
    group.calls.clear()
    gone = sent_card(project="delta")
    assert sends(group) == [(GROUP, 1001), (CHAT, None)] and tg_row(gone)[0] == "sent" and chat_of(gone) is None
    assert '"telegram.topic_forgotten"' in caplog.text
    group.fail_topic = None
    group.calls.clear()
    sent_card(project="delta")
    assert [m for m, _ in group.calls] == ["createForumTopic", "sendMessage"] and sends(group) == [(GROUP, 1002)]


def test_a_passing_error_retries_the_topic_and_a_refusal_falls_back(group: FakeTelegram) -> None:
    at = datetime.now(UTC)
    sent_card(project="delta")  # topic 1001
    group.fail_topic = "connect"
    group.calls.clear()
    card = post_out(project="delta")
    assert asyncio.run(telegram.send_due(at)) == 0
    state, _, attempts, next_at = tg_row(card)
    assert sends(group) == [(GROUP, 1001)]
    assert (state, attempts, next_at) == ("pending", 1, db.iso(at + timedelta(minutes=1)))
    group.fail_topic = None
    group.calls.clear()
    assert asyncio.run(telegram.send_due(at + timedelta(minutes=1))) == 1
    assert sends(group) == [(GROUP, 1001)] and tg_row(card)[0] == "sent" and chat_of(card) == GROUP
    group.fail_topic = "gone"  # a refusal: the private chat, in the same attempt
    group.calls.clear()
    gone = post_out(project="delta")
    assert asyncio.run(telegram.send_due(at + timedelta(minutes=1))) == 1
    assert sends(group) == [(GROUP, 1001), (CHAT, None)] and tg_row(gone)[0] == "sent" and chat_of(gone) is None


def test_create_forum_topic_hitting_a_network_error_retries(group: FakeTelegram) -> None:
    at = datetime.now(UTC)
    group.fail_topic = "create-connect"
    card = post_out(project="delta")
    assert asyncio.run(telegram.send_due(at)) == 0
    assert sends(group) == [] and tg_row(card)[0] == "pending" and tg_row(card)[2] == 1
    group.fail_topic = None
    group.calls.clear()
    assert asyncio.run(telegram.send_due(at + timedelta(minutes=1))) == 1
    assert [m for m, _ in group.calls] == ["createForumTopic", "sendMessage"] and sends(group) == [(GROUP, 1001)]
    assert chat_of(card) == GROUP
