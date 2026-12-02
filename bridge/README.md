# Bridge

Long-polls `GET /bus/in?wait=15` on the Router (tailnet) and delivers each `in` message to the live orchestrator of its project, through that session's router channel (`channel.py`, below).

The bridge, the channel and the `bus` command are standard-library Python (3.9 or later) and run on macOS and Linux. "Install" below is for macOS only (launchd); on Linux run `bridge.py` under your own supervisor, with the env of "Env".

- **Delivery:** for a message whose project is in live state (`GET /bus/live`), the bridge connects to the socket of that live session, `~/.cache/router/channels/<session_id>.sock` (so a session that is not live is never reached), sends one JSON line `{content, meta: {bus_id, project, file, received_at}}` (`content` is the text unchanged; `file` only for a message from a Drive file) and waits up to 10 s for `ok`, which the channel writes only after the event is in the session. On `ok` the bridge acks at once (`POST /bus/in/ack`). A message is never sent twice in one run: one delivered but not yet acked is only acked again; the channel also shows a `bus_id` once, so a late `ok` or a bridge restart before the ack shows nothing twice. A bridge delivers only to sessions whose socket is on its own machine: for a live session with no socket file here it skips the project's messages (no connect, no ack, no retry, one `skip <project>: session <id> is not on this machine` log line when the skip starts or the session changes), and still posts the 5-minute note with the reason `<project>'s session is on another machine and was not delivered from there.` So two bridges on two machines can share the queue: each delivers its own sessions, and once one has delivered and acked, the backend answers the other's note with `noted: false`.
- **One project never blocks another:** each project's messages go, in order, through their own worker thread. A failed socket (missing, refused, timeout, or an answer other than `ok`) is retried with a backoff of up to 15 s.
- **Waiting:** the bridge long-polls `GET /bus/in?wait=15&after=<highest id seen>`, which holds until a newer message arrives, so it never spins. While a message waits for its registered project to come online, it polls with `wait=5` and refreshes live state every 5 s, so a new orchestrator gets its queue within seconds.
- **Not delivered:** once a message is 5 min old (`created_at`) and still undelivered, the bridge calls `POST /bus/in/undelivered {id, reason}` once per run, for every such message; for one the backend has noted already it ignores the repeat (`noted: false`). The reason is in plain words: `<project> has no live orchestrator; the message waits and is delivered when it comes online.`, or `<project>'s orchestrator did not take the message (<type or answer>); the bridge keeps trying.` A bad name (no project, or one not in the registry) is noted by the backend at once, when the watcher stores the message, with the valid names; the bridge's 5-min note for it carries the same text, and only counts as the note when the backend had no registry yet. The message stays queued.
- **Network errors:** backoff from 1 s up to 60 s; it never exits.
- **Logs:** only message ids, lengths and error types, never the text or the token.
- **Registry cache:** at most every 60 s the bridge fetches `GET /bus/projects` (5 s timeout) and writes it to `~/.cache/router/projects.json` (`{"projects": [...]}`, as the backend returns it). The channel matches folders against it.
- **Live cache:** every 30 s (every 5 s while a message waits for its project) it mirrors `GET /bus/live` to `~/.cache/router/live.json` (`{"live": [{project, session_id, name, cwd, heartbeat_at}]}`). Delivery takes each project's session from it, and the Stop hook (`hooks/last_message.py`) reads it.
- Both caches are written to a `.tmp` file in the same folder, synced, then renamed, so a reader never sees half a file. The folder is created if missing. A failed fetch logs one line and keeps the old file.

## Google renewal

The Router writes Drive files as the owner with an OAuth refresh token (scope `drive.file` only). The consent screen stays in Testing, so each token dies after 7 days; the bridge renews it. The flows are in `google_oauth.py`: the device flow on a machine without a browser, else the loopback flow with PKCE on a Mac.

- **Check:** next to the registry fetch, every 60 s, the bridge calls `GET /bus/google/consent` (`{due, reason, expires_at}`). With `ROUTER_GOOGLE_DEVICE_CLIENT` (a "TVs and Limited Input devices" client JSON on one line, under `installed` like the Desktop one) it uses the device flow; else with `ROUTER_GOOGLE_OAUTH_CLIENT` (the Desktop client JSON) the loopback flow below; else it logs one line and skips. A device client that does not parse is logged once and ignored.
- **Device flow:** when due and none runs, a daemon thread asks Google for a code and sends the ⚡ action card "Renew Google access for the Router (weekly)": open the link on any device, the phone is fine; enter the code; press Allow; the code works for about 30 minutes, and a new card comes if it is missed. Its button opens Google's page. The thread polls Google every `interval` seconds (5 s more after `slow_down`) until the owner allows, denies, or the code expires, checks that `drive.file` was granted and sends `POST /bus/google/token {refresh_token, expires_in, client: "device"}`.
- **One device card per 6 h:** while consent stays due, a new card with a new code comes at most every 6 h; the card time and the number of cards in this due period are kept in `~/.cache/router/google.json`, so a restart sends none early. A card after the first says it replaces the earlier one and that the earlier code no longer works. Once consent is no longer due, the count is cleared. A restart during a wait sends no new card: the 6 h rule holds. A card that fails to post (the backend down) is tried again after 10 min, not at every check, so Google is not asked for a new code each minute; that time is kept in the same file.
- **Loopback renewal:** when due and none runs, a daemon thread opens a listener on `127.0.0.1`, sends the ⚡ action card "Renew Google access for the Router (weekly)" (`POST /bus/out`, project null; `re` says why: expires within a day, stopped working, or not set up) and waits up to 23 h. When the owner opens it on this Mac and presses Allow, it exchanges the code, checks that `drive.file` was granted and sends `POST /bus/google/token {refresh_token, expires_in}`. Denied, timed out or failed: nothing is posted, and the next card comes after the day is over.
- **One card a day:** the time of the last card and the running wait (`started_at`, `deadline`) are kept in `~/.cache/router/google.json`. A wait that ends (token sent, denied, timed out) is cleared, and the next card waits until a day has passed since the last one.
- **Restart:** a restart of the bridge drops the listener, so the last card's link is dead. If the file still holds a wait whose deadline is ahead and consent is still due, the restarted bridge sends a fresh card at once, with a new listener and link; its description says the previous link no longer works.
- The thread never blocks or stops delivery. Logs hold the card's message id and the outcome, never a token, code or the client secret.

**First consent, or by hand** (from the repo root; the card goes to Telegram, open it on this Mac):

```sh
/usr/bin/python3 scripts/google_consent.py ~/Downloads/client_secret_….json --post
```

`--post` sends the token to the backend; `--out <file>` writes a 0600 env file with `ROUTER_GOOGLE_OAUTH_CLIENT` only (for the backend's env and `~/.zshrc`; the token is never written to a file); `--print-url-only` prints the URL instead of sending the card. Then export `ROUTER_GOOGLE_OAUTH_CLIENT` in `~/.zshrc` and restart the bridge.

## Env

Env: `ROUTER_BRIDGE_TOKEN` (required, export it in `~/.zshrc`), `ROUTER_GOOGLE_DEVICE_CLIENT` or `ROUTER_GOOGLE_OAUTH_CLIENT` (for the Google renewal) and `ROUTER_URL` (default in `app/private.json`; with it `ROUTER_OWNER`, the owner's name in the channel's texts). launchd does not read `~/.zshrc`, so the plist runs `/bin/zsh -c 'source ~/.zshrc; exec python3 bridge.py'`. Without the token the job logs an error and launchd retries once a minute. The token stays out of the repo and out of the plist.

## Install

From the repo root (installs the bridge job and the `bus` command):

```sh
mkdir -p ~/.local/bin && ln -sf "$PWD/bridge/bus.py" ~/.local/bin/bus && sed -e "s|__BRIDGE_DIR__|$PWD/bridge|" -e "s|__HOME__|$HOME|" bridge/local.router.bridge.plist > ~/Library/LaunchAgents/local.router.bridge.plist && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.router.bridge.plist
```

## Channel

`channel.py` is the router channel: a stdio MCP server that Claude Code loads as a development channel (capability `experimental["claude/channel"]`, events `notifications/claude/channel`). Its MCP `instructions` are `prompts/channel-instructions.md`, read at start.

- **Start:** it finds its session (parent `claude` pid, then `~/.claude/sessions/<pid>.json`), takes `realpath(cwd)` and matches it against `~/.cache/router/projects.json`, every `folder` realpath'ed too: equal is the project's orchestrator, inside is a sender, anything else is unknown. It sends `POST /bus/channel/hello` and shows the answer in the session as one `<channel source="router">` event (meta `kind=hello`, `status`, `project`). If the Router, the session file, the cache or the token is missing, it says so once and retries every 30 s. Claude Code shows channel events only if that `claude` was started with `--dangerously-load-development-channels` naming `server:router` (below), and gives the server no sign of it, so the channel reads the flag from the `claude` process's argv (unreadable: it assumes on). Without the flag (after `/restart`, say) it logs `channels off`, says no hello and never listens or heartbeats, so the session is never live and its messages wait; its instructions and its first tool result say to restart with the flags, and the tools still work.
- **Online:** it listens on `~/.cache/router/channels/<session_id>.sock` (0600; a stale socket is replaced only if nothing answers on it), pushes each line the bridge sends as one event, and answers `ok` only after the event is written. A `bus_id` already pushed (of the last 1000) is answered `ok` without a second event. If it cannot listen, it says `bye`, so the project is offline, and says why in the session. It heartbeats every 30 s with the session name re-read (the `-n` name replaces an auto-generated one a little after start). `live: false` means another session took over: the listener stops and the session is told. A session that was only silent (a sleeping Mac) stays live as long as nobody took over. On `/exit` Claude Code closes stdin and sends SIGTERM; on either (or SIGHUP) the channel removes its socket file, sends `bye` (1.5 s timeout) and exits, once, so the project is offline at once and a restart is not refused.
- **Tools:** `reply` (answer a message by its `bus_id`; the Router files it under that message's project), `send` (for the orchestrator and senders), `register` (only for an unknown folder) and `teams` (only for the live orchestrator: sets the project's teams in `projects.yaml`, the list replacing them all; `[]` when it works alone) post to the Router and return its answer, or its error (a 422 reason, say) as the tool's text. `register` and `teams` wait up to 90 s, and a failed one tells the agent to call it again (safe: a repeat of a written entry answers `registered`, the same teams `unchanged`). When `register` answers `registered`, the channel says hello again at once (unless channels are off) as that project's orchestrator (its folder is the session's), so the session goes online without a restart. Hellos run one at a time, so the connector and a `register` never both open the socket. `reply` and `send` take `kind` (`info` by default, `action`, `confirm` or `conflict`: what the message needs from the owner; the tool descriptions say when to use each) and `re` (one line, ≤ 200: what it answers). `description` is optional for kind `action`. A tool used in the wrong role says why. Each call runs in its own thread, so a slow Router never holds up the session's other requests.
- **Log:** `~/Library/Logs/router-channel.log` (at 1 MB it moves to `.1`): ids, lengths and error types, never message text or the token. Stdout carries JSON-RPC only.

## Starting a session

The channel reaches a session only if Claude Code was started with it. Start the project's orchestrator in the project's folder (the one in `projects.yaml`), with `<repo>` the absolute path of this repository:

```sh
claude --mcp-config '{"mcpServers": {"router": {"command": "/usr/bin/python3", "args": ["<repo>/bridge/channel.py"]}}}' \
  --dangerously-load-development-channels server:router
```

- `--mcp-config` loads `channel.py` as the MCP server named `router`; `--dangerously-load-development-channels server:router` lets its events into the session. Both are required; without the second the session is never live (above).
- Optional: `-n <project>-orchestrator` names the session; `--allowedTools="mcp__router__reply mcp__router__send mcp__router__register mcp__router__teams"` (one argument, joined by `=`) lets the channel's tools run without a prompt. Started in a subfolder of a project, the same command makes a sender; in a folder of no project, the channel asks the session to register.
- A session started with `--dangerously-skip-permissions` acts on a message without asking; read "Security" in the top-level `README.md` first.

At each launch Claude Code asks to confirm the development channel: press Enter once. The banner then shows `server:router · no MCP server configured with that name`; that line is false, the channel is loaded (the hello event shows it).

## `bus` command

A client for the tailnet paths (`docs/api.md`, Bus): `bus ack`, `bus out` and `bus reply`; see `bus -h` and `bus <command> -h`. It reads `ROUTER_BRIDGE_TOKEN` and `ROUTER_URL` from env; if the token is missing or empty (a session started before the export), it takes it from the last `export ROUTER_BRIDGE_TOKEN=` line of `~/.zshrc` (one level of quotes stripped, comment lines ignored) and never prints it. Pass free text as `--opt=value` (e.g. `--description="-5% drop"`), so a value starting with `-` is not taken for an option.

`bus reply --to=<bus id> --title=… [--description=…] [--context=…] [--link=…]…` answers a bus message: it posts an `out` message with `in_reply_to` that id and no project, so the Router takes the project of the message answered. It takes the same `--kind`, `--re`, `--url` and `--button` as `bus out`. `bus out` stays for notes that answer nothing.

`bus out --drive-file-id=<id> [--drive-file-name=<name>]` links the reply's file in `router-inbox/from-router` (stored as the message's `drive_file`). The id alone is allowed (the name is then null); a name without an id is a usage error. `--kind=info|action|confirm|conflict`, `--re=<what it answers>`, and for an action `--url=` and `--button=` set the card (`docs/api.md`, "Telegram"); `--description` may be left out for `--kind=action` only.

On an HTTP error it prints the status and the server's `error` (or `detail` for 422) to stderr and exits 1, as it does for a missing token. Usage errors exit 2.

## Check

```sh
tail -f ~/Library/Logs/router-bridge.log
launchctl print gui/$(id -u)/local.router.bridge | grep -E 'state|last exit'
```

After you change `~/.zshrc` or the script, restart: `launchctl kickstart -k gui/$(id -u)/local.router.bridge`.

## Uninstall

```sh
launchctl bootout gui/$(id -u)/local.router.bridge && rm ~/Library/LaunchAgents/local.router.bridge.plist ~/.local/bin/bus
```

## Tests

`cd bridge && /usr/bin/python3 -m unittest` (or `uv run pytest bridge/` from the repo root).
