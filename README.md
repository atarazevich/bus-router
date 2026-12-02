# Router

Carries the owner's messages to the projects they concern and the projects' replies back. See `docs/api.md` for the contract.

## Overview

The owner talks to voice Claude. Voice Claude writes each message as a file to a Google Drive folder, `router-inbox/to-router`. This backend watches that folder and queues each file as an `in` message. A bridge on the owner's machine delivers each message into the Claude Code session that leads the project it names, through a Claude Code channel. The project answers with the channel's `reply` tool; the backend sends the answer to the owner's Telegram as a card, and writes it as a file to `router-inbox/from-router`, which voice Claude reads. The two folders are the history: files are never edited or deleted, and what was processed lives in the database. A message stays queued until the session acknowledges it, so a sleeping machine or a crashed session loses nothing. Nothing is public: the bus is reached only over a tailnet, and the rest goes through Drive and Telegram.

Parts: the backend (`app/`, one container), the bridge and the `bus` CLI (`bridge/`), a Claude Code Stop hook (`hooks/`), the skill for voice Claude (`skills/router/`), and the prompts (`prompts/`): the router channel's instructions to a project's session, the instructions for voice Claude, and the rule a project adds for answering outside the channel. They are templates: `{ROUTER_...}` stands for a value from your settings (the channel fills `{ROUTER_OWNER}` itself).

The backend holds the Drive watcher (`app/watcher.py`), the `in`/`out` message table, the tailnet bus `/bus/*`, Telegram for `out` messages, the project registry, the last-message writer and `/health`.

Each `out` message reaches the owner's Telegram as a card: the source (the project's emoji and name, or `🧭 router`), what it needs from the owner (kind `info`, `action`, `confirm` or `conflict`; the Router's own `not_delivered` and `router`), the line it answers (`re`, or the opening words of the message replied to), then the bold title and the description (`docs/api.md`, "Telegram"). The Router's notes (an invalid `projects.yaml`, a refused second orchestrator, a registration) are `out` messages of kind `router` too, so they are stored, retried and get the same card.

## Contract

**What it is for.** One owner, many projects, each led by a Claude Code session on the owner's Mac. The owner speaks to voice Claude; the Router carries what they said to the right project's session and brings the answer back to their Telegram and to Drive, without the owner switching between sessions. It is not a chat between agents and not a multi-user service.

**Preconditions.**
- The bridge, the channel, the Stop hook and the `bus` command are standard-library Python (3.9 or later) and run on macOS and Linux. The install in `bridge/README.md` is for macOS only: a launchd job, the system `/usr/bin/python3`. On Linux run `bridge/bridge.py` under your own supervisor with the same env; it logs to its standard output, and the channel and hook logs still go to `~/Library/Logs`. A machine without a browser renews Google access with the device flow (`bridge/README.md`, "Google renewal"). Claude Code on the machine of the project sessions, with development channels (`bridge/README.md`, "Starting a session").
- The backend needs Docker (or Python 3.12 with uv) on a machine that stays up; a Google Cloud service account (`ROUTER_DRIVE_SA_JSON`) with viewer on the Drive folder `router-inbox` and writer on `router-inbox/last` and `projects.yaml`; a Desktop OAuth client of the same Google Cloud project for the from-router files (`ROUTER_GOOGLE_OAUTH_CLIENT`); a Telegram bot (`ROUTER_TELEGRAM_BOT_TOKEN`) and the owner's chat id; a tailnet (Tailscale, say) that joins the Mac and the backend's host.
- Voice Claude with access to the owner's Google Drive.

**Dependencies.** The backend's Python packages are in `pyproject.toml`, pinned in `uv.lock`; `uv sync` installs them, and the Docker image does the same at build. The bridge, the channel, the `bus` command, the hook and `scripts/google_consent.py` use the standard library only and run on the system Python as they are; nothing is installed for them. The tests need pytest (`uv sync` installs it).

**What the bridge install touches** (`bridge/README.md`, "Install"): it links `~/.local/bin/bus` to `bridge/bus.py`, writes `~/Library/LaunchAgents/local.router.bridge.plist` and loads it into launchd. The job starts the bridge through `/bin/zsh -c 'source ~/.zshrc; ...'` (see the plist), so launchd runs your shell profile at every start of the bridge; keep `~/.zshrc` free of anything that should not run unattended. When they run:
- the bridge writes its caches under `~/.cache/router/` (`projects.json`, `live.json`, `google.json`), and each channel its socket in `~/.cache/router/channels/`;
- the logs go to `~/Library/Logs/router-bridge.log`, `router-channel.log` and `router-last-hook.log`;
- they read `ROUTER_BRIDGE_TOKEN` from the environment or from its `export` line in `~/.zshrc` (you add that line; nothing writes `~/.zshrc`), and the channel reads `~/.claude/sessions/<pid>.json` of its own session (never the `.key` file); the hook reads the transcript of a live orchestrator's turn;
- `~/.claude/settings.json` changes only if you add the Stop hook to it by hand ("Stop hook" below);
- the channel runs `ps` to read its parent `claude` process's name and command line (the channel flag);
- the hook sends the last assistant message of every turn of a live orchestrator to the backend, which writes it to Drive, `router-inbox/last/<project>.md`; other sessions send nothing;
- the channel log and the hook log move to `.1` at 1 MB (one old file is kept); `router-bridge.log` is written by launchd and is not rotated;
- `scripts/google_consent.py --out <file>` writes a mode 0600 env file with the OAuth client at that path.

The backend writes the database at `ROUTER_DB`, a daily backup into `backups/` beside it, and deletes all backups but the newest 14 (only files named like a backup).

It does **not** touch anything else: no other file in `~/.claude`, no shell profile, no system folder, no `sudo`, and no Drive file (the backend alone writes to Drive: it creates the from-router files and the to-router files of Telegram answers, and overwrites only `last/` files and `projects.yaml`; it deletes nothing). "Uninstall" in `bridge/README.md` removes the job, the plist and the `bus` link; the caches and logs stay until you delete them.

## Security

The router channel tells each session to treat a channel message as the owner's own request, as if typed in its tab (`prompts/channel-instructions.md`). That trust holds only if nobody else can write a message:
- Share the `to-router` Drive folder with nobody but the owner and voice Claude (and the backend's service account, which only reads it). Anyone who can drop a file there gives an order.
- Set `ROUTER_TELEGRAM_CHAT_ID` to the owner's private chat and, with a group, `ROUTER_TELEGRAM_GROUP_ID` to the owner's group, so only the owner's chat and the owner's own updates in that group count as answers.
- A file dropped into `to-router` is a command. A session started without permission prompts (`--dangerously-skip-permissions`, or a broad `--allowedTools`) acts on it without asking; the channel's instructions still ask for the owner's yes before an irreversible step, but that is a request to the model, not a lock.
- Keep `ROUTER_BRIDGE_TOKEN` secret: whoever has it can read the queue and post as any project, register projects, make a session of their own the live orchestrator of a project (`GET /bus/live` lists the live session ids and `POST /bus/channel/bye` frees one), replace the Google refresh token (`POST /bus/google/token`) and send cards with URL buttons. The bus listens only on `ROUTER_BIND`, a tailnet address.
- Each channel's socket `~/.cache/router/channels/<session_id>.sock` is mode 0600, so any process of the same user on that machine can write to it, and a line written there reaches the session as the owner's message.
- The Google OAuth refresh token is kept in plain text in the database and so in its backups. Its scope is `drive.file`: it reads and changes only the files the Router created, but it can create new files in any folder of the owner's Drive, `to-router` included, where a new file is read as a message.
- Voice Claude reads documents (Drive files, the from-router answers, whatever the owner shows it) and can itself be steered by instructions hidden in them; what it then writes to `to-router` reaches the sessions as the owner's words.

## Drive watcher

Voice Claude writes one file per message to `router-inbox/to-router` (setting `ROUTER_DRIVE_TO_ROUTER`), named `YYYY-MM-DD_HHMM_<project>.<ext>`. Every 10 s the backend reads the Drive changes feed as the service account and stores each new file in that folder as one `in` message: the body unchanged as `text` (a Google Doc is exported as text/plain, minus the BOM Drive adds), the project from the name (null for `unknown` or another name), and `source_file: {id, name}`. The bridge then delivers it to the live orchestrator of its project through the router channel (`bridge/README.md`). A file is stored once per Drive id, never again after an edit. The page token sits in the `drive_state` table and is saved only after its files are stored. When no token is stored (the first run, or after an error dropped it), the watcher lists the whole folder as well (start token first), so files made before or during an outage are not skipped. Not-UTF-8 files, and files Drive refuses three times (a 4xx other than 429), become a message that says so; 429, 5xx and network errors are retried without end, holding the token; empty files wait for their first edit. Nothing is written to Drive; the files stay as they are.

## Project registry

`projects.yaml` directly in `router-inbox` (setting `ROUTER_DRIVE_ROOT`) is the one list of projects: `projects: [{name, about, folder, teams?}]`, where `folder` (required) is the absolute path of the project's root on the machine of its sessions and `teams` (optional) the list its orchestrator keeps with the channel's `teams` tool; `GET /bus/projects` leaves out a missing `teams`. The owner edits it on Drive; an editor may make a new file on each edit and trash the old one, so the backend finds it by name, never by id. Every 60 s one `files.list` call returns the newest non-trashed `projects.yaml` with its id and version; a new (id, version) pair is downloaded and validated strictly (`docs/api.md`, "Projects"). A valid one replaces the list in the `drive_state` table; an invalid one is logged, the last good list stays, and the owner gets one Router note per bad pair. No file found keeps the last good list and is logged once per outage. `GET /bus/projects` returns the list; the bridge caches it for the hook. A new project registers itself with the channel's `register` tool: the backend appends it to the current `projects.yaml` in place and the list is live at once (`docs/api.md`, "Registering").

## Last message

`POST /bus/last` takes a registered orchestrator's last message (from the hook, below), answers 202 and writes it in the background to `router-inbox/last/<project>.md` (setting `ROUTER_DRIVE_LAST`): a header line `# <project> · <session> · <YYYY-MM-DD HH:MM>` (in `ROUTER_TIME_ZONE`), a blank line, the text unchanged. Per project only the newest message (by `at`) waits; an older one, from a slow post of an earlier turn, is ignored. A file is written at most once per 5 s. The service account finds the file by name and overwrites it in place; it cannot create files, so a missing `<project>.md` is created by the Router with that message, as the owner, through the owner's OAuth grant (the one of the from-router writer). Without a usable grant, or when the creation fails, it is logged, nothing is sent to the owner, and the project's next message tries again. Drive keeps the revisions.

## from-router files

Every `out` message also becomes a file in `router-inbox/from-router` (setting `ROUTER_DRIVE_FROM_ROUTER`), created as the owner, since the service account cannot create files in the owner's Drive. The name is `YYYY-MM-DD_HHMM_<project or router>[_action][_re-<to-router file name without extension>].md` in `ROUTER_TIME_ZONE` time at the message's creation; the content is the card's `From:`, `Kind:` and `In reply to:` lines, then `Title:`, `Description:`, `Context:`, `Links:` and, for an action, `URL:`, empty fields left out (`docs/api.md`, "Out: from-router files"). Every 10 s, and at once when an `out` message or a new refresh token is stored, the writer creates the pending files oldest first with a `files.create` multipart upload, then records `drive_file` (so `drive_pending` turns false). A message posted with its own `drive_file` is never written. Each file carries the message id in `appProperties` (`router_message_id`) and is looked up by it before it is created, so a lost reply or a crash before recording never makes a second file. A multi-line value continues on lines indented by two spaces. 429, 5xx and network errors, and 401, 403 or 404 (a refused token, a rate limit or quota, the folder out of reach: not the message's fault), stop the tick, logged once per outage, and the next tick retries; another 4xx is counted on the message, and after 3 it stays pending. Only messages created on or after `ROUTER_DRIVE_BACKFILL_FROM` (ISO time; default: the writer's first start, stored in `drive_state` only once the writer runs) are written, so the older backlog stays pending.

The writer uses the Router's Desktop OAuth client in the Router's own Google Cloud project, scope `drive.file` only (it sees only the files it created). The client JSON is `ROUTER_GOOGLE_OAUTH_CLIENT`; without it the writer is off ("from-router writer off" in the log). The refresh token is not in the env: the consent screen stays in Testing mode, so a token lives 7 days, and the consent runs on the Mac (it needs a localhost listener there; `scripts/google_consent.py`). The new token reaches the backend by `POST /bus/google/token` and is kept in `drive_state` with its expiry (7 days when the Mac sends none, a Testing token's life); `GET /bus/google/consent` says when a new consent is due (no token, a token Google refused, or less than 24 h left). Without a usable token the writer idles and the messages stay pending; when Google refuses the token (`invalid_grant`) it is marked invalid until a new one is posted. Tokens and the client secret are never logged.

## Stop hook (Mac)

`hooks/last_message.py` is a global Claude Code Stop hook: after every turn of every session on the Mac it checks whether the session is a project's live orchestrator and, if so, posts that turn's last assistant message to `POST /bus/last`. Stdlib only, on `/usr/bin/python3`.

- **Deciding** reads only local files: the hook's JSON on stdin and `~/.cache/router/live.json`, the bridge's mirror of `GET /bus/live` (`bridge/README.md`). The entry whose `session_id` is the session's gives the project and the session name; no session files and no registry are read. Any other session exits at once, sends nothing and logs nothing.
- **Sending:** the text is `last_assistant_message`, or else the text blocks of the last assistant message in the transcript (read from the end, at most its last 8 MB, joined by a blank line). A detached child (`--send`) posts `{project, session, text, at}` with `ROUTER_BRIDGE_TOKEN` to `ROUTER_URL` (default as the bridge's), 3 s timeout, no proxy; the session never waits for it. The child takes the token from the session's environment; if it is missing or empty (a session started before the export), from the last `export ROUTER_BRIDGE_TOKEN=` line of `~/.zshrc` (one level of quotes stripped, comment lines ignored). Only the child reads `~/.zshrc`, never the deciding path, and the value is never logged. With neither, every turn logs "ROUTER_BRIDGE_TOKEN is not set" and nothing is sent.
- **Never in the way:** it always exits 0 and prints nothing. Errors (no `live.json`, bad stdin, no token, backend down) go one line each to `~/Library/Logs/router-last-hook.log`: time, session name (the session id before a match), short reason, never the text or the token. At 1 MB the log moves to `router-last-hook.log.1`.

Install: add this to `hooks.Stop` in `~/.claude/settings.json` (keep any entries already there), with `<repo>` the absolute path of this repository:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/usr/bin/python3 <repo>/hooks/last_message.py", "async": true, "timeout": 5}]}]}}
```

Remove: delete that entry from `hooks.Stop`. Nothing else is left behind but the log and the bridge's cache files.

## Run

Fill in the settings first ("Settings" below; the backend does not start without them), then:

```
uv sync
ROUTER_DB=./router.db uv run uvicorn app.main:app --port 8000
```

Env: `ROUTER_BRIDGE_TOKEN`, `ROUTER_DRIVE_SA_JSON` (without it the watcher, the registry poll and the last-message writer are off); optional `ROUTER_TELEGRAM_BOT_TOKEN` and `ROUTER_TELEGRAM_CHAT_ID` (Telegram is skipped until both are set), `ROUTER_TELEGRAM_GROUP_ID` (the group with a topic per project; without it every card goes to the private chat), `ROUTER_GOOGLE_OAUTH_CLIENT` (without it the from-router writer is off), `ROUTER_GOOGLE_DEVICE_CLIENT` (to refresh a grant made with the device flow), `ROUTER_DRIVE_BACKFILL_FROM`, `ROUTER_DB` (default `/data/router.db`, the container's volume; outside a container set a path you can write, such as `./router.db`). The owner's own ids, addresses and names are settings (see "Settings" below).

Voice Claude's skill is `skills/router/SKILL.md` with `{ROUTER_...}` placeholders: upload the output of `python3 scripts/fill_skill.py`, which fills them from the settings, never the file itself. The same script fills any other template given as its argument: `python3 scripts/fill_skill.py prompts/voice-claude.md` prints voice Claude's instructions filled in. A missing setting stops it with one line naming it.

## Settings

The owner's own ids, addresses and names are not in the code. Each is read from the environment first, then from `app/private.json` (`app/config.py`). That file is not in this repository: copy `app/private.example.json` to `app/private.json` and fill in your values, or export them. A missing one stops the backend, the `bus` command (`bus -h` still works) and `fill_skill.py` with one line naming it.

- `ROUTER_URL`: the backend's address for the bridge, the hook and the scripts, e.g. `http://100.x.y.z:8000`.
- `ROUTER_DRIVE_ROOT`: the Drive folder id of `router-inbox`, where `projects.yaml` lives.
- `ROUTER_DRIVE_TO_ROUTER`, `ROUTER_DRIVE_FROM_ROUTER`, `ROUTER_DRIVE_LAST`: the Drive folder ids of `to-router`, `from-router` and `last/`.
- `ROUTER_TIME_ZONE`: the IANA time zone of file names and headers, e.g. `Europe/Berlin`.
- `ROUTER_OWNER`: the owner's name in the texts sessions read; else "the owner".
- `ROUTER_BIND`: the address `docker-compose.yml` publishes the port on, e.g. a tailnet address `100.x.y.z`. Read only by Compose, where it is required.
- `ROUTER_PORT`: the host port `docker-compose.yml` publishes, default `8000`. Read only by Compose.

## Test

```
uv run pytest                                   # the backend (tests/)
uv run python -m pytest bridge hooks scripts    # the bridge, the channel, the bus command, the hook, the consent script
```

On a Mac without uv, the stdlib parts run under the system Python as well: `cd bridge && /usr/bin/python3 -m unittest`, `/usr/bin/python3 hooks/test_last_message.py` and `/usr/bin/python3 -m unittest discover -s scripts -p 'test_google*'`. The tests set the settings they need; none needs `app/private.json`.

## Run it with Docker Compose

The backend is one container (`Dockerfile`). On the machine that hosts it, with the settings and the env above exported or in a `.env` file next to `docker-compose.yml`:

```
ROUTER_BIND=100.x.y.z docker compose up -d --build
curl http://100.x.y.z:8000/health
```

`ROUTER_BIND` is the address the port (`ROUTER_PORT`, default 8000) is published on: the host's tailnet address, so the bus is reached only over the tailnet. The database lives in the `router-data` volume. Nothing is public.
