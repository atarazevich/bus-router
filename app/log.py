"""JSON-lines logging to stdout. Callers pass fields; never pass secrets."""

import json
import logging
from typing import Any

logger = logging.getLogger("router")


def event(name: str, level: int = logging.INFO, **fields: Any) -> None:
    logger.log(level, json.dumps({"event": name, **fields}, ensure_ascii=False, default=str))


def error_text(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


class _NoQuery(logging.Filter):
    """Drops the query string from uvicorn access lines: a query never reaches the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


_no_query = _NoQuery()


def redact() -> None:
    """No query string in the access log; no httpx request lines (Telegram URLs hold the bot token)."""
    access = logging.getLogger("uvicorn.access")
    if _no_query not in access.filters:
        access.addFilter(_no_query)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
