#!/usr/bin/python3
"""Google consent by the owner, so the backend can create its own Drive files as the owner.

    /usr/bin/python3 scripts/google_consent.py <client_secret_….json> [--post] [--out <env file>] [--print-url-only]

For the first consent and by hand; the bridge renews it weekly by itself (bridge/README.md). The flow is
bridge/google_oauth.py. The consent URL goes to the owner as a ⚡ action card (POST /bus/out, token as for the
bridge), or is printed with --print-url-only; the script waits up to 30 min on 127.0.0.1 for Google's redirect,
exchanges the code and checks the grant. Then:
  --post  sends the refresh token to the backend (POST /bus/google/token {refresh_token, expires_in}).
  --out   writes a 0600 env file with ROUTER_GOOGLE_OAUTH_CLIENT only, for the backend's env and ~/.zshrc.
The token goes to the backend, never into a file. At least one of the two is required.

Exit codes: 0 ok, 1 error. Never prints the client secret, the code or a token. Stdlib only; macOS python3 (3.9).
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.error
from typing import List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge"))
from bridge import error_reason, post_json, token as bridge_token  # noqa: E402
from google_oauth import Client, ConsentError, check, consent, expires_in, parse_client, token_call  # noqa: E402

WAIT_SECONDS = 30 * 60
CARD = {
    "kind": "action",
    "project": None,
    "title": "Allow Google access for the Router",
    "description": "Open it on your Mac (the Router waits there for Google's answer), choose your account and "
                   "press Allow. It lets the Router create its own files in Drive; it cannot see your other files.",
    "button": "Allow Google access",
    "re": "Router writes the from-router files itself",
}
OK, ERROR = 0, 1


def write_env(path: str, client_line: str) -> None:
    if "'" in client_line or "\n" in client_line:
        raise ValueError("the client holds a quote or a newline")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # also for a file that existed
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"ROUTER_GOOGLE_OAUTH_CLIENT='{client_line}'\n")


def http_failure(e: Exception) -> str:
    return f"HTTP {e.code} {error_reason(e)}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("client_json", help="the Desktop OAuth client JSON from the Cloud console")
    p.add_argument("--post", action="store_true", help="send the refresh token to the backend")
    p.add_argument("--out", help="env file to write with the client only (mode 0600)")
    p.add_argument("--print-url-only", action="store_true", help="print the consent URL instead of posting the card")
    args = p.parse_args(argv)
    if not args.post and not args.out:
        p.error("give --post, --out or both")

    try:
        with open(args.client_json, encoding="utf-8") as f:
            client: Client = parse_client(f.read())
    except (OSError, ValueError, KeyError) as e:
        print(f"cannot read the client JSON: {type(e).__name__}", file=sys.stderr)
        return ERROR
    if args.out:
        write_env(args.out, client.line)
        print(f"written: {args.out}")
    if not args.post:
        return OK
    bus_token = bridge_token()
    if not bus_token:
        print("ROUTER_BRIDGE_TOKEN is not set", file=sys.stderr)
        return ERROR

    def send_url(url: str) -> None:
        if args.print_url_only:
            print(url)
        else:
            post_json("/bus/out", {**CARD, "url": url}, bus_token)
            print("Card sent to Telegram.")
        print(f"Waiting up to {WAIT_SECONDS // 60} min for Google's answer ...", flush=True)

    try:
        tokens = consent(client, send_url, WAIT_SECONDS)
    except ConsentError as e:
        print(str(e), file=sys.stderr)
        return ERROR
    except OSError as e:
        print(f"posting the card failed: {http_failure(e)}", file=sys.stderr)
        return ERROR
    print("refresh_token: received")

    verdict = check(tokens)
    for line in verdict.lines:
        print(line)
    if not verdict.ok:
        return ERROR
    refresh_token = str(tokens["refresh_token"])
    try:
        if not token_call(client, {"grant_type": "refresh_token", "refresh_token": refresh_token}).get("access_token"):
            raise ConsentError("no access_token")
        print("refresh grant: works")
    except ConsentError as e:
        print(f"refresh grant failed: {e}", file=sys.stderr)
        return ERROR
    try:
        post_json("/bus/google/token", {"refresh_token": refresh_token, "expires_in": expires_in(tokens)}, bus_token)
    except OSError as e:
        print(f"posting the token failed: {http_failure(e)}", file=sys.stderr)
        return ERROR
    print("token sent to the backend")
    return OK


if __name__ == "__main__":
    sys.exit(main())
