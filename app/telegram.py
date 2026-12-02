"""Telegram for the bus: each `out` message goes to the owner's chat as a card (docs/api.md "Telegram"), built for
progressive disclosure: who sends it and what it needs from the owner (kind), the bold title, what it answers, then up to
four lines of description. An action has a URL button; a confirm has Yes and No; "More", when there is more, expands
the card in place.

The owner's answers become `in` messages (docs/api.md "Telegram", its answers section): a Yes/No press, a Telegram
reply to a card (to the card's project) and plain text (to router, or in a project's topic to that project). Only the owner's
chat counts, and in the group only the owner's own updates. Each is stored once: a card holds one answer (tg_answer), and an in
message from Telegram holds the chat and Telegram message id it came from (unique).

With the group ROUTER_TELEGRAM_GROUP_ID set, a project's cards go to its own forum topic there, created on its
first card; the Router's cards and those without a project stay in the private chat. A topic send Telegram refuses
falls back to the private chat in the same attempt; a passing error (network, 429, 5xx) retries the topic later.

Updates arrive by getUpdates polling (no webhook). The bot token is part of every API URL, so it never
reaches a log line: httpx request logging is off (log.redact) and error texts are scrubbed.
"""

import asyncio
import hashlib
import html
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import httpx
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from app import bus, config, db, log, outfiles, registry
from app.models import ROUTER_KINDS, Message

API = "https://api.telegram.org"
LIMIT = 4096
TRUNCATED = "\n\n… (truncated; full text in the router database)"
SENDER_IDLE_SECONDS = 30
BACKOFF_SECONDS = (60, 300, 1500)  # wait before retry 1, 2, 3; after that the message stays failed
POLL_TIMEOUT = 50
UPDATE_ATTEMPTS = 5  # an update whose handling fails this often is skipped, with a router note
UPDATE_BACKOFF = 2.0  # seconds times the failures so far, before the update is fetched again
ROUTER_PROJECT = "router"  # where plain text and answers to unknown cards go
UNKNOWN_CARD = "[answer to an unknown card] "
ONLY_TEXT = "Only text reaches the projects."
CHOICES = {"yes": "✅ You answered: Yes", "no": "❌ You answered: No"}

_wake: asyncio.Event | None = None
_accepted: set[str] = set()  # sent, but recording it failed: never sent again by this process


class Chat(BaseModel):
    id: int
    type: str | None = None
    title: str | None = None


class User(BaseModel):
    id: int | None = None
    is_bot: bool = False


class InlineButton(BaseModel):
    callback_data: str | None = None


class Markup(BaseModel):
    inline_keyboard: list[list[InlineButton]] = []


class TgMessage(BaseModel):
    message_id: int
    chat: Chat
    sender: User | None = Field(None, alias="from")
    text: str | None = None
    reply_to_message: "TgMessage | None" = None
    reply_markup: Markup | None = None
    message_thread_id: int | None = None
    is_topic_message: bool = False


class CallbackQuery(BaseModel):
    id: str
    data: str | None = None
    message: TgMessage | None = None
    sender: User | None = Field(None, alias="from")


class ForumTopic(BaseModel):
    message_thread_id: int


class Update(BaseModel):
    update_id: int
    callback_query: CallbackQuery | None = None
    message: TgMessage | None = None


class Reply(BaseModel):
    ok: bool
    description: str | None = None
    result: JsonValue = None


class TelegramError(Exception):
    pass


class Refused(TelegramError):
    """A 4xx answer other than 429: Telegram will not take this request, so sending it again will not help."""


Updates = TypeAdapter(list[Update])


def bot_token() -> str | None:
    return config.optional("ROUTER_TELEGRAM_BOT_TOKEN")


def chat_id() -> str | None:
    return (config.optional("ROUTER_TELEGRAM_CHAT_ID") or "").strip() or None


def group_id() -> str | None:
    return (config.optional("ROUTER_TELEGRAM_GROUP_ID") or "").strip() or None


def enabled() -> bool:
    return bool(bot_token() and chat_id())


def scrub(e: BaseException) -> str:
    text = log.error_text(e)
    token = bot_token()
    return text.replace(token, "<bot-token>") if token else text


async def call(http: httpx.AsyncClient, method: str, payload: dict[str, JsonValue]) -> JsonValue:
    r = await http.post(f"{API}/bot{bot_token()}/{method}", json=payload)
    reply = Reply.model_validate_json(r.content)
    if not reply.ok:
        error = Refused if 400 <= r.status_code < 500 and r.status_code != 429 else TelegramError
        raise error(f"{method}: {r.status_code} {reply.description}")
    return reply.result


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _fit(text: str) -> str:
    """At most LIMIT characters, never cutting an HTML entity in half."""
    if len(text) <= LIMIT:
        return text
    cut = text[:LIMIT - len(TRUNCATED)]
    amp = cut.rfind("&")
    if amp > cut.rfind(";"):
        cut = cut[:amp]
    return cut + TRUNCATED


KINDS = {"info": "ℹ️ For your information", "action": "⚡ Action needed", "confirm": "✋ Confirmation needed",
         "conflict": "⚠️ Conflict", "not_delivered": "📭 Not delivered", "router": "🧭 Router"}
ROUTER = "🧭 router"
# A project's emoji: by its position in projects.yaml, so the first 12 never share one. None of the kind emoji or 🧭.
PALETTE = ("🦊", "🐙", "🌵", "🍋", "🚀", "🐳", "🍄", "🔮", "🍉", "🦉", "🌸", "🎲")
GIST = 80  # the "in reply to" fallback: the opening words of the message answered
SHORT_LINES = 4  # the card's description lines; the rest is behind "More"
LINE = 200  # a description line longer than this counts as ceil(len / LINE) lines


def emoji(project: str, names: list[str]) -> str:
    """palette[position % 12] in the registry; a name not in it (a stale one) by a stable hash of the name."""
    if project in names:
        return PALETTE[names.index(project) % len(PALETTE)]
    return PALETTE[int(hashlib.sha256(project.encode()).hexdigest(), 16) % len(PALETTE)]


def routers(m: Message) -> bool:
    """A Router card: its own kinds, or no project. Its source line is the Router, and it stays in the private chat."""
    return m.project is None or m.kind in ROUTER_KINDS


def origin(m: Message, names: list[str]) -> str:
    """The source line, plain text: the project's emoji and name, or the Router."""
    if routers(m) or m.project is None:  # the second test only narrows the type
        return ROUTER
    return f"{emoji(m.project, names)} {m.project}"


def _cut(text: str, n: int) -> str:
    """The first n characters, cut at a word, with "…" when cut."""
    if len(text) <= n:
        return text
    return text[:n + 1].rsplit(" ", 1)[0][:n].rstrip() + "…"


def gist(text: str) -> str:
    return _cut(" ".join(text.split()), GIST)


def short(text: str) -> tuple[str, bool]:
    """The first SHORT_LINES lines of a description, and whether anything was left out. A line longer than LINE
    counts as ceil(len / LINE) lines; one that does not fit is cut at a word, with "…". Whole lines left out get no
    "…": the More button says there is more."""
    text = text.strip()
    kept: list[str] = []
    room = SHORT_LINES
    for line in text.split("\n"):
        size = max(1, -(-len(line) // LINE))
        if size > room:
            if room:
                kept.append(_cut(line, room * LINE))
            return "\n".join(kept).rstrip(), True
        kept.append(line)
        room -= size
    return text, False


def in_reply(m: Message, answered: str | None) -> str | None:
    """The "in reply to" line, plain text: `re`, or else the opening words of the message answered."""
    return m.re or (gist(answered) if answered else None)


def header(m: Message, answered: str | None, names: list[str]) -> str:
    """The card's top lines: "source · kind" and the bold title (the notification preview), then the "in reply to"
    line. `answered`: the text of the message it replies to (the fallback)."""
    lines = [_esc(f"{origin(m, names)} · {KINDS[m.kind or 'info']}"), f"<b>{_esc(m.title or '')}</b>"]
    if re := in_reply(m, answered):
        lines.append(f"↩ <i>{_esc(re)}</i>")
    return "\n".join(lines)


def card(m: Message, top: str) -> str:
    return _fit(f"{top}\n\n{_esc(short(m.description)[0])}" if m.description else top)


def expanded(m: Message, top: str) -> str:
    """The card with the full description, the context and the links, under the same top lines."""
    parts = [top, *(_esc(p) for p in (m.description, m.context) if p)]
    if m.drive_links:
        parts.append("\n".join(_esc(link) for link in m.drive_links))
    return _fit("\n\n".join(parts))


def more(m: Message) -> bool:
    return bool(m.context or m.drive_links or (m.description and short(m.description)[1]))


def url_button(m: Message) -> list[JsonValue]:
    return [{"text": m.button, "url": m.url}] if m.kind == "action" else []


def buttons(m: Message, answer: str | None = None, full: bool = False) -> dict[str, JsonValue] | None:
    """A confirm's Yes/No row until it is answered (callback data `<id>:yes`, `<id>:no`); below it an action's URL
    button, and "More" when there is more and the card is not `full` (expanded). More's callback data is the message
    id, as for the "Context" button of cards sent before, so those still expand."""
    rows: list[JsonValue] = []
    if m.kind == "confirm" and answer is None:
        rows.append([{"text": "Yes", "callback_data": f"{m.id}:yes"}, {"text": "No", "callback_data": f"{m.id}:no"}])
    row = url_button(m) + ([{"text": "More", "callback_data": m.id}] if more(m) and not full else [])
    if row:
        rows.append(row)
    return {"inline_keyboard": rows} if rows else None


def project_names() -> list[str]:
    return [p.name for p in registry.current().projects]


def answered(conn: sqlite3.Connection, m: Message) -> str | None:
    """The replied-to message's text (or title), needed for a missing `re`."""
    if m.in_reply_to and not m.re:
        row = conn.execute("SELECT COALESCE(text, title) FROM messages WHERE id = ?", (m.in_reply_to,)).fetchone()
        return row[0] if row else None
    return None


def _top(conn: sqlite3.Connection, m: Message, names: list[str]) -> str:
    """The card's header."""
    return header(m, answered(conn, m), names)


# Sending, with retries.

def next_retry(failures: int, at: datetime) -> str | None:
    """When to retry after this many failures, or None when retries are used up."""
    return db.iso(at + timedelta(seconds=BACKOFF_SECONDS[failures - 1])) if failures <= len(BACKOFF_SECONDS) else None


def _due(at: str) -> list[tuple[Message, str]]:
    """Each due message with its card header."""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM messages WHERE direction = 'out' AND tg_state = 'pending'"
                            " AND (tg_next_at IS NULL OR tg_next_at <= ?) ORDER BY rowid", (at,)).fetchall()
        names = project_names()
        return [(m, _top(conn, m, names)) for m in map(db.to_message, rows)]


def _sent(message_id: str, tg_message_id: int, tg_chat_id: int | None) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE messages SET tg_state = 'sent', tg_message_id = ?, tg_chat_id = ?, tg_next_at = NULL"
                     " WHERE id = ?", (tg_message_id, tg_chat_id, message_id))


def topic_project(m: Message) -> str | None:
    """The project whose topic in the group gets this card; None: the private chat."""
    if group_id() and m.project and not routers(m) and m.project != ROUTER_PROJECT:
        return m.project
    return None


def _topic(group: int, project: str) -> int | None:
    with db.connect() as conn:
        row = conn.execute("SELECT thread_id FROM topics WHERE chat_id = ? AND project = ?", (group, project)).fetchone()
    return row[0] if row else None


def _keep_topic(group: int, project: str, thread_id: int) -> None:
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO topics (chat_id, project, thread_id) VALUES (?, ?, ?)",
                     (group, project, thread_id))


def _forget_topic(group: int, project: str, thread_id: int) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM topics WHERE chat_id = ? AND project = ? AND thread_id = ?",
                     (group, project, thread_id))


async def _to_topic(http: httpx.AsyncClient, group: int, project: str, payload: dict[str, JsonValue]) -> int:
    """Send the card to the project's topic, creating the topic first if it has none. Returns the card's message id.
    A topic Telegram no longer knows is forgotten, so the next card creates a new one."""
    thread_id = await asyncio.to_thread(_topic, group, project)
    if thread_id is None:
        created = await call(http, "createForumTopic", {"chat_id": group, "name": project})
        thread_id = ForumTopic.model_validate(created).message_thread_id
        await asyncio.to_thread(_keep_topic, group, project, thread_id)
        log.event("telegram.topic_created", project=project, thread_id=thread_id)
    try:
        result = await call(http, "sendMessage", payload | {"chat_id": group, "message_thread_id": thread_id})
    except TelegramError as e:
        if "thread not found" in str(e).lower() or "TOPIC_DELETED" in str(e):
            await asyncio.to_thread(_forget_topic, group, project, thread_id)
            log.event("telegram.topic_forgotten", project=project, thread_id=thread_id)
        raise
    return TgMessage.model_validate(result).message_id


async def _deliver(http: httpx.AsyncClient, m: Message, payload: dict[str, JsonValue]) -> tuple[int, int | None]:
    """Send the card to its place: the project's topic, else (or when Telegram refuses it) the private chat. Returns
    the card's message id and its chat (None: the private chat). A passing error on the topic is raised, so the card
    stays pending and its retry tries the topic again."""
    if project := topic_project(m):
        group = int(group_id() or 0)
        try:
            return await _to_topic(http, group, project, payload), group
        except Refused as e:
            log.event("telegram.topic_failed", id=m.id, project=project, error=scrub(e))
    result = await call(http, "sendMessage", payload | {"chat_id": chat_id()})
    return TgMessage.model_validate(result).message_id, None


def _failed(message_id: str, at: datetime) -> int:
    """Count a failed send and schedule the retry (BACKOFF_SECONDS). Returns the failures so far."""
    with db.connect() as conn:
        attempts = conn.execute("SELECT tg_attempts FROM messages WHERE id = ?", (message_id,)).fetchone()[0] + 1
        retry_at = next_retry(attempts, at)
        conn.execute("UPDATE messages SET tg_attempts = ?, tg_next_at = ?, tg_state = ? WHERE id = ?",
                     (attempts, retry_at, "pending" if retry_at else "failed", message_id))
    return attempts


async def send_due(at: datetime | None = None) -> int:
    """Send every due `out` message. Returns how many were sent."""
    at = at or datetime.now(UTC)
    sent = 0
    async with httpx.AsyncClient(timeout=POLL_TIMEOUT + 20) as http:
        for m, top in await asyncio.to_thread(_due, db.iso(at)):
            if m.id in _accepted:
                continue
            payload: dict[str, JsonValue] = {"text": card(m, top), "parse_mode": "HTML",
                                             "link_preview_options": {"is_disabled": True}}
            if markup := buttons(m):
                payload["reply_markup"] = markup
            try:
                tg_message_id, tg_chat_id = await _deliver(http, m, payload)
            except Exception as e:
                attempts = await asyncio.to_thread(_failed, m.id, at)
                log.event("telegram.send", ok=False, id=m.id, attempts=attempts, error=scrub(e))
                continue
            sent += 1
            _accepted.add(m.id)
            try:
                await asyncio.to_thread(_sent, m.id, tg_message_id, tg_chat_id)
                _accepted.discard(m.id)
                log.event("telegram.send", ok=True, id=m.id)
            except Exception as e:
                log.event("telegram.send", ok=True, id=m.id, recorded=False, error=scrub(e))
    return sent


def notify() -> None:
    """Wake the sender: an `out` message was stored. Called in the app's event loop."""
    if _wake is not None:
        _wake.set()


async def sender() -> None:
    global _wake
    _wake = asyncio.Event()
    while True:  # send, then wait until woken or SENDER_IDLE_SECONDS pass
        _wake.clear()
        try:
            await send_due()
        except Exception as e:
            log.event("telegram.sender_error", error=scrub(e))
        try:
            await asyncio.wait_for(_wake.wait(), SENDER_IDLE_SECONDS)
        except TimeoutError:
            pass


# The owner's answers: button presses, replies and plain text.

class Card(NamedTuple):
    message: Message
    top: str  # the card's header, with the choice line once answered
    answer: str | None  # a confirm's choice: "yes", "no" or None


def _card(conn: sqlite3.Connection, row: sqlite3.Row) -> Card:
    m = db.to_message(row)
    top = _top(conn, m, project_names())
    return Card(m, f"{top}\n{CHOICES[row['tg_answer']]}" if row["tg_answer"] else top, row["tg_answer"])


def _out(conn: sqlite3.Connection, message_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute("SELECT * FROM messages WHERE id = ? AND direction = 'out'",
                                           (message_id,)).fetchone()
    return row


def _load(message_id: str) -> Card | None:
    with db.connect() as conn:
        row = _out(conn, message_id)
        return _card(conn, row) if row else None


def insert_in(conn: sqlite3.Connection, text: str, project: str, in_reply_to: str | None,
              tg_message_id: int | None, tg_chat_id: int | None = None) -> str | None:
    """An `in` message via Telegram. None when the Telegram message it came from is stored already."""
    message_id = db.new_id()
    created = conn.execute(
        "INSERT OR IGNORE INTO messages (id, direction, project, text, drive_links, created_at, in_reply_to, via,"
        " tg_message_id, tg_chat_id) VALUES (?, 'in', ?, ?, '[]', ?, ?, 'telegram', ?, ?)",
        (message_id, project, text, db.now(), in_reply_to, tg_message_id, tg_chat_id)).rowcount
    return message_id if created else None


def _press(out_id: str, choice: str, card_tg_id: int, tg_chat_id: int | None) -> tuple[str | None, Card | None]:
    """Store a Yes/No press once per card. Returns the new in message's id (None: answered already) and the card as
    answered (None: not in the database; the answer goes to router, once per Telegram card)."""
    text = choice.capitalize()
    with db.connect() as conn:
        if _out(conn, out_id) is None:
            return insert_in(conn, UNKNOWN_CARD + text, ROUTER_PROJECT, None, card_tg_id, tg_chat_id), None
        new = conn.execute("UPDATE messages SET tg_answer = ? WHERE id = ? AND tg_answer IS NULL",
                           (choice, out_id)).rowcount
        row = _out(conn, out_id)
        assert row is not None
        in_id = insert_in(conn, text, row["project"] or ROUTER_PROJECT, out_id, None) if new else None
        return in_id, _card(conn, row)


def _reply(text: str, card_tg_id: int | None, tg_message_id: int, tg_chat_id: int | None = None,
           thread_id: int | None = None) -> str | None:
    """Store the owner's text: to the card's project when it replies to a card, else to the project of the topic it was
    written in, else to router. tg_chat_id: None for the private chat, else the group. None: stored already."""
    with db.connect() as conn:
        if card_tg_id is None:
            topic = conn.execute("SELECT project FROM topics WHERE chat_id = ? AND thread_id = ?",
                                 (tg_chat_id, thread_id)).fetchone() if tg_chat_id and thread_id else None
            project = topic["project"] if topic else ROUTER_PROJECT
            return insert_in(conn, text, project, None, tg_message_id, tg_chat_id)
        row = conn.execute("SELECT id, project FROM messages WHERE direction = 'out' AND tg_message_id = ?"
                           " AND tg_chat_id IS ?", (card_tg_id, tg_chat_id)).fetchone()
        if row is None:
            return insert_in(conn, UNKNOWN_CARD + text, ROUTER_PROJECT, None, tg_message_id, tg_chat_id)
        return insert_in(conn, text, row["project"] or ROUTER_PROJECT, row["id"], tg_message_id, tg_chat_id)


def _stored(in_id: str, how: str) -> None:
    """Wake the /bus/in long-polls and the writer of the to-router history file."""
    log.event("telegram.answer", id=in_id, how=how)
    bus.notify_in()
    outfiles.notify()


async def _edit(http: httpx.AsyncClient, at: TgMessage, text: str, markup: dict[str, JsonValue] | None) -> None:
    """Edit a card in place; no markup removes its buttons. An edit to the same content is not an error; a failed
    edit is logged, not raised: nothing is lost, and the next press edits again."""
    edit: dict[str, JsonValue] = {"chat_id": at.chat.id, "message_id": at.message_id, "text": text,
                                  "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    if markup:
        edit["reply_markup"] = markup
    try:
        await call(http, "editMessageText", edit)
    except (TelegramError, httpx.HTTPError) as e:
        if "not modified" not in str(e):
            log.event("telegram.edit", ok=False, message_id=at.message_id, error=scrub(e))


async def _on_press(http: httpx.AsyncClient, query: CallbackQuery, at: TgMessage, tg_chat_id: int | None) -> None:
    """Yes/No (`<id>:yes`, `<id>:no`): stored once, and the card, short or expanded as it is, shows the choice without
    the row; a repeat press edits it again (an earlier edit may have failed). "More" (or an older card's "Context";
    data: the bare id): the card expanded in place. Always answered; only a failure to store raises."""
    ack: dict[str, JsonValue] = {"callback_query_id": query.id}
    try:
        out_id, _, choice = (query.data or "").partition(":")
        if choice in CHOICES:
            in_id, shown = await asyncio.to_thread(_press, out_id, choice, at.message_id, tg_chat_id)
            if in_id is None:
                ack["text"] = "Already answered"
            else:
                _stored(in_id, "press")
            if shown is not None:
                m, top, answer = shown
                more_shown = at.reply_markup is not None and any(
                    b.callback_data == m.id for row in at.reply_markup.inline_keyboard for b in row)
                full = more(m) and not more_shown  # More was pressed: keep it expanded
                await _edit(http, at, expanded(m, top) if full else card(m, top), buttons(m, answer, full=full))
        elif not choice and out_id and (loaded := await asyncio.to_thread(_load, out_id)) is not None:
            m, top, answer = loaded
            await _edit(http, at, expanded(m, top), buttons(m, answer, full=True))
            log.event("telegram.context", id=m.id)
    finally:
        try:
            await call(http, "answerCallbackQuery", ack)
        except (TelegramError, httpx.HTTPError) as e:  # e.g. too old after a retry
            log.event("telegram.answer_query", ok=False, error=scrub(e))


async def _on_message(http: httpx.AsyncClient, message: TgMessage, tg_chat_id: int | None) -> None:
    """The owner's text: stored once (by chat and Telegram message id) and marked 👀. Commands are ignored; anything else gets
    one reply that only text is read. Inside a topic Telegram marks every message as a reply to the topic's first
    message (its id is the thread id): that is plain text, not a reply to a card."""
    thread_id = message.message_thread_id if message.is_topic_message else None
    if message.text is None:
        await call(http, "sendMessage", {"chat_id": message.chat.id, "text": ONLY_TEXT,
                                         "reply_parameters": {"message_id": message.message_id},
                                         **({"message_thread_id": thread_id} if thread_id else {})})
        return
    if message.text.startswith("/"):
        return
    target = message.reply_to_message
    if target and target.message_id == message.message_thread_id:
        target = None
    card_tg_id = target.message_id if target and target.sender and target.sender.is_bot else None
    in_id = await asyncio.to_thread(_reply, message.text, card_tg_id, message.message_id, tg_chat_id, thread_id)
    if in_id is None:
        return
    _stored(in_id, "reply" if card_tg_id else "text")
    try:
        await call(http, "setMessageReaction", {"chat_id": message.chat.id, "message_id": message.message_id,
                                                "reaction": [{"type": "emoji", "emoji": "👀"}]})
    except (TelegramError, httpx.HTTPError) as e:
        log.event("telegram.react", ok=False, error=scrub(e))


async def handle_update(http: httpx.AsyncClient, update: Update) -> None:
    """A button press or a message, only from the owner's chat, or from the owner in the group (their user id is their
    chat's id; a card's own sender is the bot, so a press is checked by the query's sender). Any other is logged without its
    content."""
    query = update.callback_query
    at = query.message if query else update.message
    if at is None:
        return
    sender = query.sender if query else at.sender
    tg_chat_id: int | None = None  # the private chat
    if str(at.chat.id) != chat_id():
        if str(at.chat.id) != group_id() or sender is None or str(sender.id) != chat_id():
            log.event("telegram.other_chat", update_id=update.update_id, chat_id=at.chat.id, chat_type=at.chat.type,
                      title=at.chat.title, sender_id=sender.id if sender else None)
            return
        tg_chat_id = at.chat.id
    if query is not None:
        await _on_press(http, query, at, tg_chat_id)
    else:
        await _on_message(http, at, tg_chat_id)


async def poller() -> None:
    offset: int | None = None
    failures = 0  # failed tries of the first update not confirmed yet
    async with httpx.AsyncClient(timeout=POLL_TIMEOUT + 20) as http:
        while True:
            payload: dict[str, JsonValue] = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            try:
                updates = Updates.validate_python(await call(http, "getUpdates", payload))
            except Exception as e:
                log.event("telegram.poll_error", error=scrub(e))
                await asyncio.sleep(5)
                continue
            for update in updates:
                try:
                    await handle_update(http, update)
                except Exception as e:
                    failures += 1
                    log.event("telegram.update_error", update_id=update.update_id, attempts=failures, error=scrub(e))
                    if failures < UPDATE_ATTEMPTS:  # not confirmed: the next poll brings it again
                        await asyncio.sleep(UPDATE_BACKOFF * failures)
                        break
                    log.event("telegram.update_skipped", update_id=update.update_id, error=scrub(e))
                    await bus.note(f"A Telegram message could not be stored: {type(e).__name__}",
                                   "Please send it again.")
                failures = 0
                offset = update.update_id + 1
