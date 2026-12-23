"""Shared, read-only access and strict UTC intervals for the local reports."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def instant(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("missing timestamp")
    parsed = datetime.fromisoformat(value)
    if len(value) == 10:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        raise ValueError("timestamps must have a zone")
    return parsed.astimezone(timezone.utc)


def boundary(value: str) -> datetime:
    try:
        return instant(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD or an ISO timestamp with UTC offset") from None


def utc(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def readonly(path):
    uri = Path(path).expanduser().resolve(strict=True).as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        yield con
    finally:
        con.close()


def emit(report):
    """Emit aggregates or reviewed previews. Never echo malformed source data."""
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))


def command(fn):
    def run(args):
        try:
            result = fn(args)
            emit(result)
            if result.get("status") in {"PARTIAL", "NEEDS_CONTEXT", "REVIEW"}:
                raise SystemExit(2)
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, OverflowError) as exc:
            print(json.dumps({"status": "UNAVAILABLE", "reason": type(exc).__name__}),
                  file=sys.stderr)
            raise SystemExit(3) from None
    return run
