# Messages from the router

The owner's messages reach a project's orchestrator through the router channel: a `<channel source="router" …>` event in a Claude Code session started in the project folder with the router channel attached. The channel's instructions say how to answer: once, with its `reply` tool. Everything you send reaches the owner's Telegram and the `from-router` folder on Drive.

Outside such a session (a team, a terminal), answer a bus message with `bus reply --to=<bus id> --title=… --description=…`, and send a note that answers nothing with `bus out`.

When you write, leave a short thread of the reason, what led to this, so a reader who has not seen your conversations understands where it came from.
