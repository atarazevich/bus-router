# Router API

The Router carries the owner's messages to their projects and the projects' replies back. Voice Claude writes the owner's messages as files in Google Drive; the backend stores each as an `in` message; the bridge delivers it through the router channel to the live orchestrator session of its project, which answers through the channel's tools as an `out` message; the backend sends that reply to Telegram.

Everything is served on the tailnet port only (`ROUTER_URL`, e.g. `http://100.x.y.z:8000`). Nothing is public. Models are strict: an unknown field → 422.

## Message

`{id, direction: "in"|"out", project: str|null, text: str|null, title: str|null, description: str|null, context: str|null, drive_links: [str], created_at, delivered_at: time|null, read_at: time|null, in_reply_to: id|null, source_file: FileRef|null, drive_file: FileRef|null, kind: "info"|"action"|"confirm"|"conflict"|"not_delivered"|"router"|null, re: str|null, url: str|null, button: str|null, drive_pending: bool, via: "drive"|"telegram"|null, answer_to: str|null}`

`FileRef` is `{id: str, name: str|null}`, a Drive file.

- `in`: `text` is set; `title`, `description`, `context` are null; `source_file` is the Drive file it came from (both fields set); for a Telegram answer it is the answer's history file in to-router, null until that is written. `delivered_at` is set when the bridge acks it, after the project's channel confirmed the event is in the session.
- `out`: `title` is set, and `description` too for every kind but `action`; `context` may be null; `text` is null. `drive_file` optionally links the reply's file in `router-inbox/from-router`; its `name` may be null.
- `kind` says what an `out` message needs from the owner:
  - `info`: nothing is needed from the owner. This is the default.
  - `action`: only the owner can do it. `url` (http/https, ≤ 2000) is required, `button` (≤ 40) defaults to "Open", `description` is optional.
  - `confirm`: a yes/no or a choice from the owner. Its card has Yes and No buttons (see "Telegram"); they may also answer through voice Claude.
  - `conflict`: something doesn't match what was agreed, or two instructions disagree.
  - `not_delivered` and `router` are set only by the Router. `router` covers its system notes: new project registered, registry invalid, a second orchestrator refused. Those notes are `out` messages of kind `router` with `project` null, so they also get a from-router file.
  - Only `action` carries `url` and `button`. `kind`, `url` and `button` are null on `in` messages.
- `re`: one short line, at most 200 characters, giving the meaning of the question or task this message closes. Null when the sender gave none.
- `via: "drive"|"telegram"`, only on `in` messages: where the message came from. Null on `out` messages. `in` messages stored without it read as `drive`.
- `answer_to`: in `GET /bus/in`, the title of the message this one answers (`in_reply_to`); null otherwise.
- `drive_pending` is true on every `out` message without a `drive_file`: its from-router file is still to be written (see "Out: from-router files").
- `project` is stored trimmed and lowercased, at most 64 characters; null means "no project".
- `read_at` is not set by anything; it is null.
- Every `out` message has `source_file` null.
- Limits on `out`: `title` ≤ 200 characters, `description` ≤ 1000, `context` ≤ 20000, at most 20 `drive_links` of ≤ 500 characters each, `drive_file.id` 1–200, `drive_file.name` ≤ 500, `re` ≤ 200. Over a limit → 422. These limits apply to input only: an `in` message's `text` and `source_file.name` have none.

## In: the Drive watcher

Voice Claude creates one file per message in the Drive folder `router-inbox/to-router` (setting `ROUTER_DRIVE_TO_ROUTER`). Name: `YYYY-MM-DD_HHMM_<project>.<ext>`, with `unknown` as the project when there is none; a Google Doc has no extension. The body is only the message text.

The backend reads Drive as the service account in `ROUTER_DRIVE_SA_JSON`, with scope `drive`; Drive's sharing limits what it can do: viewer on `router-inbox`, writer on `router-inbox/last` and on the current `projects.yaml` only; it edits only those files (see "Last message" and "Registering"). It never creates, moves, renames or deletes a file; "processed" lives only in the database.

1. Every 10 s it reads the changes feed (`changes.list`, `includeRemoved=false`) from the stored page token and keeps the files whose `parents` include the folder and that are not trashed. Files anywhere else, the `router-inbox` root included, are ignored.
2. Each new file becomes one `in` message:
   - `text`: the body unchanged, decoded as UTF-8. A Google Doc is exported as `text/plain`; only the UTF-8 BOM Drive puts in front of an export is removed. A plain file keeps its bytes as they are, a BOM included.
   - `project`: the `<project>` part of the name, lowercased (letters, digits, `-`, `_`; at most 64). Null for `unknown` or a name not of that form.
   - `source_file`: `{id, name}` of the file.
   - **A bad name is noted at once.** When the stored message's project is null, or is not a `name` in the registry, the watcher at once notes it as not delivered (the same note as `/bus/in/undelivered`, stored once), with a reason in plain words. The valid names are listed in their `projects.yaml` order:
     - Unknown project: `Unknown project name "comet_run". Valid names: router, comet, beacon-app, atlas, ember. Send the message again under one of them.`
     - No project (`unknown`, or a name not of the form): `The file name "<name>" has no project. Name the file YYYY-MM-DD_HHMM_<project>.md. Valid names: …. Send the message again under one of them.`
     - The Router never guesses a project from a part of the name.
     - Before the registry has been read once (no list yet), nothing is noted at once; the bridge notes it after 5 min.
     The message stays queued, as with any note.
3. One message per Drive file id (a unique index). A file edited after it was stored is not stored again.
4. The page token is stored in the database (`drive_state`) and saved only after the files it covers are stored, so a restart neither skips nor repeats a file.
5. When no token is stored, the watcher first takes a start token, then lists the whole folder and stores every file not stored yet; a file created between the two also comes in the feed, and the dedupe drops the overlap. That happens on the first run and after any error, since an error drops the token (it may be invalid). An outage is logged once when it starts and once when it ends.
6. Special cases: a file that is not valid UTF-8 is stored as an `in` message whose text says so and names the file (logged as `watcher.not_utf8`). A file whose read fails for a passing reason (429, 5xx, network or auth error) is retried on every tick without end, holding the token back. A file Drive refuses (a 4xx other than 429, e.g. an export it will not make) is retried too, but after 3 such refusals it is stored as a message saying the file cannot be read, so the feed moves on. An empty file is not stored; its first edit brings it back in the feed. Google files other than Docs (Sheets, folders) are skipped and logged.
7. Storing a message wakes the `/bus/in` long-polls.
8. A file the Router wrote itself, such as a Telegram answer's history file (see "Out: from-router files"), carries the Drive property `router_message_id`. The watcher requests `properties` and skips such files.

## Bus (`/bus/*`, `Authorization: Bearer $ROUTER_BRIDGE_TOKEN`)

Used by the bridge, the router channel in each orchestrator session, the last-message hook and the `bus` command.

| Path | Response |
|---|---|
| `GET /bus/in?wait=&after=` | `{"messages": [Message]}`: `in` messages with `delivered_at` null, oldest first. Answers at once if there are any (with `after=<id>`: any with an id greater than `after`; ids sort by time); else holds up to `wait` seconds (default 0, max 60) and answers with all undelivered messages then, or `[]`. |
| `POST /bus/in/ack` `{"ids": [id], "project": str\|null}` | `{"acked": n}`. Sets `delivered_at`. Unknown, `out` or already delivered ids are ignored. `project` is optional; when set, it fills `project` (trimmed, lowercased) on those `in` messages where it is still null. |
| `POST /bus/out` `{title, description?, context?, drive_links?, project?, in_reply_to?, drive_file?, kind?, re?, url?, button?}` | 201 Message. Stores an `out` message and queues it for Telegram. `in_reply_to`, if set, must be an existing message id (else 422); when `project` is not given, it is taken from that message. `drive_file` is `{id, name?}`. `kind` is one of `info` (default), `action`, `confirm`, `conflict`; `reply` is accepted and stored as `info`; `not_delivered` and `router` → 422. `re` is optional, ≤ 200. |
| `POST /bus/in/undelivered` `{id, reason}` | `{"noted": bool}`. Called by the bridge once a message is 5 min old and still undelivered (a message to a registered project with nobody online; a bad name is noted at once by the watcher). Once per message (stored, shared with the watcher's note): an `out` of kind `not_delivered`, "Not delivered: <project or no project>" with the reason as its description, `in_reply_to` the message, goes to Telegram and from-router, where its file name ends in `_re-<the to-router file name>`. The message stays queued. `noted` is false when it was noted already or is delivered; an id that is not an `in` message → 422. |

- A missing or wrong token → 401. Errors are `{"error": "<reason>"}`, carry `Cache-Control: no-store`, and never echo the query, the body or the token.
- No query string is written to any log.

`bus` (in `bridge/`): `bus ack <id>... [--project=]`, `bus reply --to=<bus id> --title= [--description=] [--context=] [--link=]... [--kind=] [--re=] [--url=] [--button=]` (an `out` answering that message; its project is taken from it), and `bus out --title= --description= [--context=] [--link=]... [--project=] [--reply-to=] [--drive-file-id= [--drive-file-name=]]`. `--drive-file-id` alone sends `drive_file` with a null name; `--drive-file-name` without an id is a usage error.

### Live orchestrators (`/bus/channel/*`)

The router channel (`bridge/channel.py`, a stdio MCP channel server) runs inside each Claude Code session started with the router channel flags (`bridge/README.md`, "Starting a session"). At start it finds its session (parent `claude` pid → `~/.claude/sessions/<pid>.json` → `sessionId`, `name`) and its folder `realpath(cwd)`, and matches the folder against `~/.cache/router/projects.json`, every registry `folder` also resolved by `realpath`: equal → role `orchestrator` of that project; inside a project folder (a subfolder or a worktree under it) → role `sender` of that project; else → role `unknown`.

Claude Code shows channel events only when the session was started with `--dangerously-load-development-channels server:router`; without it, events are dropped silently and its tools still work. So at start the channel reads its `claude` process's command line. If the flag is missing it sends no hello and no heartbeat: the session is never live, messages to its project stay queued and get the 5-minute note, and its instructions and its first tool result tell it to restart with the flags. If the command line cannot be read, it assumes the flag is there.

| Path | Response |
|---|---|
| `POST /bus/channel/hello` `{session_id, name, cwd, project: str\|null, role: "orchestrator"\|"sender"\|"unknown"}` | `{"status": "online"\|"refused"\|"sender"\|"unknown", "project": str\|null, "text": str}`. `online`: the session is now the project's live orchestrator; when the project's entry has no `teams` key, `text` adds "Call the `teams` tool once with the teams you have set up now (an empty list if you work alone)." `refused`: another session is live for that project; the owner gets one Router note (kind `router`) per refused session. `sender`: may use `send`, gets no deliveries. `unknown`: `text` asks "Who are you?" with the `register` template. A hello from the session that is already live is `online`; an `orchestrator` role whose project is not in the registry is answered `unknown`. Hellos are serialized, so two for one project cannot both win. The channel shows `text` in the session as a channel event. |
| `POST /bus/channel/heartbeat` `{session_id, name}` | `{"live": bool}`. Every 30 s from a live orchestrator; updates `name` and the time. A session stays live after a gap (a sleeping Mac) unless another one took over; `false` means it did, and the channel stops its listener and says so in the session. |
| `POST /bus/channel/bye` `{session_id}` | `{}`. On a clean exit; the project goes offline at once. |
| `POST /bus/channel/register` `{session_id, name, about, folder}` | 200 `{"status": "registered"\|"action", "project": str\|null, "text": str}`. `name` matches `^[a-z0-9-]+$`; `name` and `folder` are not in the registry (else 422), except that the same `name` with the same `folder` answers `registered` again, with no second message, so a repeat after a lost answer is safe. The Router adds the entry to `projects.yaml` itself: the owner is told, never asked to edit the file. A passing Drive error (429, 5xx, network) → 503 `{error}`; the agent may try again. |
| `POST /bus/channel/teams` `{session_id, project, teams: [...]}` | 200 `{"status": "updated"\|"unchanged", "text": str}`. Only from the session that is live for `project` (else 409). Replaces that project's `teams` in `projects.yaml`. The Router edits the file in place, like registering: it replaces or adds only that entry's `teams` block (quoted lines), so comments, order and every other entry stay. The result must parse to the current list with only that entry's `teams` changed, or nothing is written. Serialized with registering; if the file changed between reading and writing it starts over once. The written list is the last good list at once. The same teams as now → `unchanged`, nothing written. The owner is not told. A Drive refusal or a failed check → 503 `{error: <reason>}` (the reasons of registering, or `could not edit`); the orchestrator may try again. |
| `GET /bus/live` | `{"live": [{project, session_id, name, cwd, heartbeat_at}]}`: orchestrators whose heartbeat is under 90 s old. |

**Registering.** The service account has writer on the current `projects.yaml`, so the Router overwrites that file in place (`files.update`, media upload; same file id, Drive keeps the revisions). It appends the entry as three quoted lines at the end of the file, so the owner's comments and order stay, and so does every project's `teams`. It checks the result before writing: it must parse to the current list plus the new entry, or nothing is written. Registrations are serialized. Right before the write it looks up the file again: if its id or version changed (the owner edited it), it starts over once from the fresh file. The update returns the new version, and the written list, validated before the write, is stored with it as the last good list, so it is live at once (no read-back). Then:
- `registered`: The owner gets a Router note (kind `router`, project null) "New project registered: <name>" with "<about> (<folder>)". The channel says hello again right away, so the session is online without a restart.
- `action` (the fallback): when there is no `projects.yaml`, the newest one is a file the service account cannot write (Drive's `capabilities.canEdit` is false, or the update is refused, e.g. someone made a new copy), the appended text would not parse as expected, or the file changed again while writing, nothing is written. The owner gets the action message (project null, so its source is the Router) "New project: <name>" with the entry and a button to `router-inbox`, and the reason (`no projects.yaml`, `not writable: <file id>`, `refused: <status>`, `could not append` or `changed while writing`). The session is told the entry waits for the owner.

A session silent for 90 s is offline for a newcomer: a crashed orchestrator blocks a new one for at most 90 s; a clean exit (`bye`) blocks nothing.

### Delivery (bridge)

For each `in` message the bridge takes its `project`. If `live.json` has a live orchestrator for it, the bridge connects to `~/.cache/router/channels/<session_id>.sock` (created by that session's channel, mode 0600), sends one JSON line `{content, meta: {bus_id, project, file, received_at}}` (meta additions below), and waits for `ok`, which the channel writes only after the event is written to the session. On `ok` the bridge acks. The channel remembers the last 1000 bus ids it pushed and answers `ok` to a repeat without pushing it again. Otherwise the bridge retries; once the message is 5 min old and still undelivered it calls `/bus/in/undelivered` with a reason in plain words: `<project> has no live orchestrator; the message waits and is delivered when it comes online.`, or `<project>'s orchestrator did not take the message (<type or answer>); the bridge keeps trying.` For no project or an unknown one it uses the watcher's texts, as a fallback when the backend had no registry list yet. Each project is retried on its own; one never blocks another. A bridge delivers only to sessions on its own machine: when the live session's socket file does not exist locally, it skips that project's messages (no connect, no ack, no socket error), so two bridges on two machines can share the queue. It still posts the 5-minute note, with the reason `<project>'s session is on another machine and was not delivered from there.`; once the other bridge has delivered, the backend answers `noted: false`.

For a message with `in_reply_to`, the meta also carries:
- `in_reply_to`: the id of that message
- `answer_to`: the title of that card
- `via`: `telegram`

So the orchestrator knows what a "Yes" answers. The content stays the text unchanged.

The session sees an event as `<channel source="router" bus_id=… project=… file=… received_at=…>text</channel>`; the terminal shows `← router: <text>`.

The bridge mirrors `GET /bus/live` every 30 s to `~/.cache/router/live.json` and the registry every 60 s to `~/.cache/router/projects.json` (atomic writes).

### Channel tools (in the session)

- `reply(bus_id, title, description?, context?, links?, kind?, re?, url?, button?)` → `POST /bus/out` with `in_reply_to = bus_id`; the project comes from that message.
- `send(title, description?, context?, links?, kind?, re?, url?, button?)` → `POST /bus/out` with the session's project (orchestrator or sender).
- `kind` is `info` (default), `action`, `confirm` or `conflict`; `re` ≤ 200. The tool descriptions say when to use each kind.
- The tool descriptions and `bus` help say: title, one line that says what happened; description, up to four short lines; everything else goes in context.
- `register(name, about)` → `POST /bus/channel/register` with the session's folder; for role `unknown`.
- `teams(teams: [{name, owns, status, schedule?}])` → `POST /bus/channel/teams` with the session's project; only for the live orchestrator (a sender gets an error). The list replaces the project's teams; the description says to call it whenever a team is added, removed, paused or renamed.

The channel's MCP `instructions` are `prompts/channel-instructions.md`.


## Projects (the registry)

`projects.yaml` directly in `router-inbox` (setting `ROUTER_DRIVE_ROOT`) is the one list of projects. The owner edits it on Drive. It is found by name, not by id: an edit may make a new file and trash the old one, so the id changes. If several non-trashed files have the name, the most recently modified wins.

```yaml
projects:
  - name: atlas             # ^[a-z0-9-]+$, unique
    about: The atlas app.    # non-empty string
    folder: /Users/ada/Projects/atlas  # absolute path of the project root, unique
    teams:                    # optional; written by the project's orchestrator (the teams tool)
      - name: atlas-backend   # session name, ^[A-Za-z0-9._-]+$, ≤ 64, unique in the project
        owns: app/, bridge/, deploys  # one line, ≤ 200
        status: active        # active | paused
        schedule: nightly     # optional, one line, ≤ 100
```

- The backend reads it at startup and every 60 s finds it with one `files.list` call (name `projects.yaml`, parent `router-inbox`, not trashed, newest `modifiedTime` first), getting its id and Drive `version`; a file whose (id, version) differs from the last one read is downloaded and validated: a mapping with only `projects`, a list of mappings with the keys `name`, `about` and `folder` and an optional `teams`, every value a non-empty string, names matching the pattern, `folder` starting with `/`, names and folders unique. An empty list is valid. `teams` is a list of at most 20 mappings with exactly the keys `name`, `owns`, `status` and an optional `schedule`, as in the example; team names are unique in the project. `teams: []` means the orchestrator works alone; no `teams` key means it has not said yet.
- A read that fails (network, or no `projects.yaml` found) keeps the last good list; it is logged once per outage.
- A valid file replaces the current list and is stored in the database with its (id, version), so a restart starts from the last good list. An invalid one is ignored: the last good list stays, the reason is logged, and the owner gets one Router note per bad (id, version): "projects.yaml is invalid", "File <id>, version N: <reason>. The Router keeps the last good list."
- `GET /bus/projects` → `{"projects": [{name, about, folder, teams?}]}` (`teams` only where the file has it), the last good list (empty until one has been read). A list stored under an older schema is dropped and the file read again.
- The bridge fetches it every 60 s and writes it atomically to `~/.cache/router/projects.json`, in the same shape. A failed fetch keeps the old file.

## Last message

A global Claude Code Stop hook (`hooks/last_message.py`) posts the last assistant message of each live orchestrator (`session_id` → project from `~/.cache/router/live.json`); the backend writes it to `router-inbox/last/<name>.md` (setting `ROUTER_DRIVE_LAST`).

| Path | Response |
|---|---|
| `POST /bus/last` `{project, session, text, at}` | 202 `{}`. `project` must be a `name` in the registry (else 422 `unknown project`). `session` ≤ 200 characters, `text` 1–1 000 000 characters, `at` an ISO-8601 time with a zone. |

- The write happens in the background. Per project only the newest message is kept, and a file is written at most once per 5 s; the last message wins. A message waiting to be written is lost on restart.
- The file is found by name in `last/` and overwritten in place (`files.update`, media upload); Drive keeps the revisions. A missing `<name>.md` is created by the Router, with that message as its content, through the owner's OAuth grant (the same as the from-router writer); later writes find and overwrite it. If there is no usable grant, or the creation fails, it is logged, nothing is sent to the owner, and the project's next message tries again. The Router never asks the owner to create a file.
- Content: `# <project> · <session> · <at in ROUTER_TIME_ZONE, YYYY-MM-DD HH:MM>`, a blank line, then `text` unchanged, UTF-8.
- A write that fails for a passing reason (429, 5xx, network) is retried on the next 5 s tick unless a newer message replaced it; a refusal (other 4xx) is logged and dropped.

## Telegram

Each `out` message is sent by bot `ROUTER_TELEGRAM_BOT_TOKEN` as a card, HTML, to one of two places:
- **The project's topic** in the group `ROUTER_TELEGRAM_GROUP_ID` (a forum: Topics on, the bot an admin with "Manage topics"), for a message with a project other than `router` and a kind other than `not_delivered` and `router`. On a project's first card the bot creates its topic (`createForumTopic`, named after the project) and stores its id; later cards go to it (`message_thread_id`).
- **The private chat** `ROUTER_TELEGRAM_CHAT_ID`, for everything else: the Router's own cards (kinds `not_delivered` and `router`), a message with no project, and project `router`.
- **Nothing is lost.** Without `ROUTER_TELEGRAM_GROUP_ID`, every card goes to the private chat. When Telegram refuses the topic (Topics off, the bot lost a right, the topic was deleted), the card goes to the private chat in the same attempt, and the refusal is logged. A passing failure (network error, 429, 5xx) is retried to the same topic after 1, 5 and 25 min, like any send. A topic Telegram reports as not found is forgotten, so the project's next card creates a new one.

A card goes to one place only. The card is built for progressive disclosure, in four levels:
1. **Notification preview (the first two lines).** Line 1 is the source and the kind: `<project emoji> <project> · <kind emoji> <kind label>`, e.g. `🌵 beacon-app · ⚡ Action needed`. Line 2 is the title in bold: what happened. So the preview shows the project and what happened.
2. **Opened: one line**, the `↩` "in reply to" line in italics, which says what it closes: `re`, else the opening words of the message replied to. The line is left out when there is neither.
3. **Up to four lines:** the first four lines of the description. A description line longer than about 200 characters counts as more than one line. Whatever does not fit moves behind "More".
4. **"More" button.** It is shown only when there is context, links, or description text that did not fit. Pressing it edits the card in place to show the full description, the context and the links, under the same top lines. An `action` message keeps its URL button, with "More" next to it when needed.

A project gets its emoji from a fixed palette of 12 by its position in `projects.yaml` (index mod 12), so emoji repeat only after 12 projects; registering only appends, so positions are stable. A name not in the registry (a stale one on an old message) gets one by a stable hash of the name (sha256). The Router itself is `🧭 router`, used for kinds `not_delivered` and `router` and for a message with no project. The kind labels are `ℹ️ For your information`, `⚡ Action needed`, `✋ Confirmation needed`, `⚠️ Conflict`, `📭 Not delivered` and `🧭 Router`. When `re` is missing and `in_reply_to` is set, the "in reply to" fallback is the first ~80 characters of that message's text, cut at a word, with "…" when cut. The card trims; the API does not refuse a long description.

A card longer than Telegram's 4096 characters is cut, never inside an HTML entity. Button presses and messages are read by `getUpdates` polling; there is no webhook. Until both are set, messages are stored and Telegram is skipped (logged once). A Telegram failure never loses a message: it stays in the database, and sending is retried after 1, 5 and 25 min.

**Answers from the owner.** The poller reads `callback_query` and `message` updates (`allowed_updates`). Updates are used from the private chat `ROUTER_TELEGRAM_CHAT_ID` and from the group `ROUTER_TELEGRAM_GROUP_ID`; in the group only those whose sender is the owner (the user id equal to `ROUTER_TELEGRAM_CHAT_ID`). Any other chat or sender is ignored and logged with the chat id, type and title, never the text. Yes/No buttons and replies work in a topic as in the private chat: the card is found by its chat and Telegram message id.

- **Yes/No buttons.** A `confirm` card has a row of **Yes** and **No** buttons (callback data `<out id>:yes` / `<out id>:no`), with **More** below them when needed.
  - A press stores an `in` message: text `Yes` or `No`, `in_reply_to` the card's id, project from the card.
  - The card is then edited. Its Yes/No row goes away, and a line `✅ You answered: Yes` (or `❌ … No`) is added, so a second press does nothing.
  - A press on a card already answered is ignored, with a short `answerCallbackQuery` notice "Already answered".
- **Reply to a card.** A Telegram reply to any card that the bot sent stores an `in` message: the owner's text unchanged, `in_reply_to` that card's id, project from the card.
- **Plain text.** In the private chat, a message that replies to no card stores an `in` message to project `router`. In a project's topic it stores an `in` message to that project, `in_reply_to` null. In the group's General topic, or a topic the Router did not create, it goes to `router`. (Inside a topic Telegram marks every message as a reply to the topic's first message; that is not a reply to a card.)
- **Unknown card.** A press, or a reply, on a card the database does not know (Telegram message id not found) goes to project `router`. Its text starts with `[answer to an unknown card] `.
- Only text is read. A photo, voice note or sticker is not stored; the bot replies once "Only text reaches the projects." Commands such as `/start` are ignored.
- **Receipt.** When an answer is stored, the bot reacts to the owner's message with 👀, in the chat and topic it came from (so does "Only text reaches the projects."). A button press shows its choice on the card instead.
- From then on, these `in` messages travel like every other: the bridge delivers them through the channel and acks them, and after 5 min undelivered they get the "Not delivered" note.

**from-router files:** the source, kind and "in reply to" lines come first, as plain text above `Title:` (see "Out: from-router files").

## Out: from-router files

The backend writes every `out` message as a file in `router-inbox/from-router` (setting `ROUTER_DRIVE_FROM_ROUTER`) as the owner, through the owner's Google OAuth consent with scope `drive.file` only. That scope lets the Router see only the files it created. Reading `to-router` stays on the service account.

- **Name:** `YYYY-MM-DD_HHMM_<project>`, in `ROUTER_TIME_ZONE` time of the message's creation. `<project>` is `router` when the project is null. After it comes `_action` for kind `action`, then `_re-<to-router file name without its extension>` when the message answers an `in` message that came from a file, then `.md`.
- **Content**, plain text in UTF-8, one field per line, with empty fields left out: `From: <emoji> <project or router>`, `Kind: <kind> (<the card's kind label>)`, `In reply to: <re or the fallback>`, `Title:`, `Description:`, `Context:`, `Links:` (comma-separated), and `URL:` for an action. A value that spans several lines continues on the next lines, each indented by two spaces.
- **Writing:** a background writer works every 10 s, and also when a new `out` message is stored. It takes the oldest messages first and creates each file with `files.create` (`text/markdown`). It then sets the message's `drive_file` {id, name}, so `drive_pending` turns false. A message posted with its own `drive_file` is never written. Each file carries `appProperties.router_message_id`. Before creating, the writer looks for a file with that id and records it if one exists. So a timeout after a successful create, or a crash before the recording, never makes a second file.
- **Failures:** a passing failure (429, 5xx, network) is retried on the next tick. A 401/403/404 means access as a whole is refused (quota, rate, folder): the tick stops, the message is not charged, and it is logged once per outage. Any other 4xx counts toward 3 attempts per message; after that the message stays pending, with a log line.
- **Backlog:** only messages created on or after `ROUTER_DRIVE_BACKFILL_FROM` get files. That defaults to the time the writer first started (stored). Earlier messages stay `drive_pending` for good.
- **Telegram answers:** the same writer, with the same lookup and retries, creates each Telegram answer's history file in `router-inbox/to-router`: `YYYY-MM-DD_HHMM_<project>_telegram.md` (`ROUTER_TIME_ZONE`), content `Via: Telegram`, `In reply to: <card title>` when there is one, a blank line, then the text unchanged. It carries the public `properties.router_message_id` (so the watcher skips it) and becomes the message's `source_file`.
- **No access:** without `ROUTER_GOOGLE_OAUTH_CLIENT` and `ROUTER_GOOGLE_DEVICE_CLIENT` the writer is off, which is logged once. Without a valid token it idles until one arrives.

### Google access (weekly)

The OAuth consent screen is in Testing: publishing needs a home page and a privacy policy on a verified own domain. So each refresh token lasts 7 days. The refresh token lives in the database, in plain text. That is the same host and the same trust level as the backend's env, and a weekly token cannot sit in the env without a redeploy. The env holds only the client JSONs, both in the backend's env and in the bridge's env: `ROUTER_GOOGLE_OAUTH_CLIENT` (the Desktop client) and `ROUTER_GOOGLE_DEVICE_CLIENT` (the device-flow client).

| Path | Response |
|---|---|
| `POST /bus/google/token` `{refresh_token, expires_in: int\|null, client: "desktop"\|"device"}` | 204. Stores the token, its `client` (optional, default `"desktop"`) and `expires_at = now + expires_in` (7 days when `expires_in` is null), clears the invalid mark and wakes the writer. The backend refreshes with that client: `ROUTER_GOOGLE_OAUTH_CLIENT` for desktop, `ROUTER_GOOGLE_DEVICE_CLIENT` for device. A grant stored before this counts as desktop. The token is never logged. |
| `GET /bus/google/consent` | `{"due": bool, "reason": "missing"\|"expires_soon"\|"invalid"\|null, "expires_at": time\|null}`. `due` is true when there is no token, when Google refused it (`invalid_grant`) since it was stored or its client is not in the backend's env (both `invalid`), or when it expires within 24 h. |

The consent needs a listener on localhost, so it runs on the Mac. The bridge checks `/bus/google/consent` every 60 s. When `due` is true, it sends the owner a ⚡ action card, "Renew Google access for the Router (weekly)": the owner opens it on the Mac and presses Allow. The bridge waits up to 23 h for Google's answer and posts the new token. It sends at most one card per 24 h. The first consent is run by hand: `scripts/google_consent.py <client json> --post`.

On a machine without a browser, the bridge renews with Google's device flow when ROUTER_GOOGLE_DEVICE_CLIENT (a 'TVs and Limited Input devices' client) is set. The ⚡ card says: open the link on any device, the phone is fine, enter the code, press Allow; the code works for about 30 minutes, and a new card comes if it is missed. The bridge waits for Google's answer and posts the token with client device. While consent is due, a new card with a new code comes at most every 6 h; it says it replaces the earlier one. Without that variable, the bridge uses the loopback flow (a machine with a browser), or stays off.

## Backup

The backend backs up its database once a day: SQLite's online backup into `backups/router-YYYY-MM-DD.db` next to `ROUTER_DB` (UTC date), checked with `integrity_check` before it gets its name. The newest 14 are kept. It checks every hour and makes today's backup if it is missing, so a restart makes no second one. A failed backup is logged and the owner gets one Router note "Router database backup failed" per day; the earlier backups are kept. The copies hold the Google token, like the database. Off-server copies are pulled from outside.

## Health

`GET /health` → `{"ok": true, "version": str}`. No token.

## Runtime env

Required: `ROUTER_BRIDGE_TOKEN`. For the watcher: `ROUTER_DRIVE_SA_JSON` (without it the watcher is off and says so in the log). Optional: `ROUTER_TELEGRAM_BOT_TOKEN`, `ROUTER_TELEGRAM_CHAT_ID`, `ROUTER_TELEGRAM_GROUP_ID` (the group with a topic per project), `ROUTER_GOOGLE_OAUTH_CLIENT` (from-router writes), `ROUTER_GOOGLE_DEVICE_CLIENT` (refreshes a grant from the device flow; set it in the backend's env and in the bridge's env on the machine without a browser), `ROUTER_DRIVE_BACKFILL_FROM`, `ROUTER_DB` (default `/data/router.db`).
