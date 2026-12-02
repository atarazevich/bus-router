"""Bearer auth for the bus: the bridge token (ROUTER_BRIDGE_TOKEN)."""

import hmac
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import config

_bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def require_bridge(creds: Credentials) -> None:
    """401 for a missing or wrong token. An unset ROUTER_BRIDGE_TOKEN matches nothing."""
    expected = config.optional("ROUTER_BRIDGE_TOKEN")
    if creds is None or not expected or not _same(creds.credentials, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or unknown token")
