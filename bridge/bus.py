#!/usr/bin/python3
"""`bus`: a session's client for the Router bus (tailnet paths); see `bus -h`.

Stdlib only; runs on the macOS system python3 (3.9). Install as a symlink in
~/.local/bin; Python resolves it, so `import bridge` finds this folder.
"""
from __future__ import annotations

import argparse
import sys
import urllib.error

try:
    from bridge import error_reason, token as bridge_token
    from bridge import post_json as post
    MISSING = ""
except RuntimeError as e:  # a missing setting (ROUTER_URL): `bus -h` still works, a request names it
    MISSING = f"bus: {e}"


def message_args(p: argparse.ArgumentParser) -> None:
    """The fields of an out message, shared by `out` and `reply`."""
    p.add_argument("--title", required=True, help="one line: what happened")
    p.add_argument("--description", help="up to four short lines; required, except for --kind=action")
    p.add_argument("--context", help="everything else: details, behind the More button")
    p.add_argument("--link", action="append", default=[], dest="links")
    p.add_argument("--kind", choices=["info", "action", "confirm", "conflict"],
                   help="what it needs from the owner (the Router's default: info)")
    p.add_argument("--re", help="one line: what this answers")
    p.add_argument("--url", help="for --kind=action: the link")
    p.add_argument("--button", help="for --kind=action: the button label (the Router's default: Open)")


def message_body(a: argparse.Namespace) -> dict[str, object]:
    body: dict[str, object] = {"title": a.title, "description": a.description, "context": a.context,
                               "drive_links": a.links}
    body.update({k: v for k, v in (("kind", a.kind), ("re", a.re), ("url", a.url), ("button", a.button)) if v})
    return body


def request_for(argv: list[str]) -> tuple[str, dict[str, object]]:
    """Parse the command line into (path, JSON body)."""
    p = argparse.ArgumentParser(prog="bus")
    sub = p.add_subparsers(dest="cmd", required=True)
    ack = sub.add_parser("ack", help="mark in messages as delivered")
    ack.add_argument("ids", nargs="+")
    ack.add_argument("--project")
    out = sub.add_parser("out", help="post an out message to the owner (a note that answers nothing)")
    message_args(out)
    out.add_argument("--project")
    out.add_argument("--reply-to")
    out.add_argument("--drive-file-id", help="the reply file in from-router")
    out.add_argument("--drive-file-name", help="its name; needs --drive-file-id")
    reply = sub.add_parser("reply", help="answer a bus message: an out message to the owner, its project taken"
                                         " from that message")
    reply.add_argument("--to", required=True, help="the bus id of the message answered")
    message_args(reply)
    a = p.parse_args(argv)
    if a.cmd == "ack":
        return "/bus/in/ack", {"ids": a.ids, "project": a.project}
    if a.cmd == "reply":
        return "/bus/out", {**message_body(a), "in_reply_to": a.to}
    if a.drive_file_name and not a.drive_file_id:
        out.error("--drive-file-name needs --drive-file-id")
    body = {**message_body(a), "project": a.project, "in_reply_to": a.reply_to}
    if a.drive_file_id:
        body["drive_file"] = {"id": a.drive_file_id, "name": a.drive_file_name}
    return "/bus/out", body


def main(argv: list[str] | None = None) -> int:
    path, body = request_for(sys.argv[1:] if argv is None else argv)
    if MISSING:
        print(MISSING, file=sys.stderr)
        return 1
    token = bridge_token()
    if not token:
        print("bus: ROUTER_BRIDGE_TOKEN is not set (export it in ~/.zshrc)", file=sys.stderr)
        return 1
    try:
        result = post(path, body, token)
        print(result["acked"] if path == "/bus/in/ack" else result["id"])
    except urllib.error.HTTPError as e:
        print(f"bus: HTTP {e.code}: {error_reason(e)}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"bus: request failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
