"""Durable effects journal — opt-in idempotency for approved tool calls.

Each gated call is identified by an *effect key*: a SHA-256 digest of the
server name, tool name, canonical JSON arguments and an optional schema
revision.  The journal records the call's lifecycle in SQLite::

    PENDING ──approve──▶ STARTED ──ok──▶ DONE
       │                    └──error / crash──▶ UNKNOWN
       └──deny / expire──▶ DENIED

Guarantees
----------
* A repeat of a ``DONE`` call returns the stored result; the tool is not
  executed again (optionally only within ``replay_window_seconds``).
* ``UNKNOWN`` effects are never retried automatically.  An operator must
  inspect the upstream system and then call :meth:`EffectJournal.resolve`.
* On open, ``STARTED`` rows become ``UNKNOWN`` (the process died mid-call)
  and ``PENDING`` rows become ``DENIED`` (the approval was never used).
* An approval reply id can authorise at most one effect (``UNIQUE``).
* One process owns a journal at a time (``flock`` on ``<path>.lock``); the
  database and lock file are created with mode ``0600``.

Usage::

    from mcp_extras import ApprovalMiddleware
    from mcp_extras.journal import EffectJournal

    journal = EffectJournal("/var/lib/approvals/effects.sqlite3")
    mw = ApprovalMiddleware(mode="all", journal=journal, schema_revision="v1")
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import mcp.types as mt
from fastmcp.tools import ToolResult
from pydantic import TypeAdapter

try:  # POSIX only; Windows users get a clear error when opening a journal.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "EffectJournal",
    "EffectState",
    "JournalEntry",
    "canonical_json",
    "effect_key",
    "freeze_args",
]

_CONTENT = TypeAdapter(list[mt.ContentBlock])


class EffectState(StrEnum):
    PENDING = "PENDING"
    STARTED = "STARTED"
    DONE = "DONE"
    DENIED = "DENIED"
    UNKNOWN = "UNKNOWN"


# ── Frozen arguments ──────────────────────────────────────────────────────────


def _check_strict(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("arguments must be strict JSON (no NaN/Infinity)")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("arguments must be strict JSON (string keys only)")
            _check_strict(v)
    elif isinstance(value, list | tuple):
        for v in value:
            _check_strict(v)
    elif value is not None and not isinstance(value, str | int | float | bool):
        raise ValueError(f"arguments must be strict JSON (got {type(value).__name__})")


def canonical_json(args: Any) -> str:
    """Return sorted, compact, strict JSON for *args* (raises ``ValueError``)."""
    _check_strict(args)
    return json.dumps(
        args, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def freeze_args(args: dict | None) -> dict:
    """Return an independent strict-JSON deep copy of *args*.

    The copy shares no mutable objects with the input, so later mutation of
    the original (or of the copy shown to an approver) cannot change what is
    dispatched.  Raises ``ValueError`` for non-JSON values.
    """
    frozen = json.loads(canonical_json(args or {}))
    if not isinstance(frozen, dict):
        raise ValueError("arguments must be a JSON object")
    return frozen


def effect_key(server: str, tool: str, args: dict, schema_revision: str = "") -> str:
    """Idempotency key: digest of server + tool + canonical args (+ revision)."""
    payload = canonical_json([server, tool, args, schema_revision])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── Result (de)serialisation ──────────────────────────────────────────────────


def _dump_result(result: ToolResult) -> str:
    return json.dumps(
        {
            "content": [c.model_dump(mode="json", by_alias=True) for c in result.content],
            "structured_content": result.structured_content,
            "meta": result.meta,
        }
    )


def _load_result(raw: str) -> ToolResult:
    data = json.loads(raw)
    return ToolResult(
        content=_CONTENT.validate_python(data["content"]),
        structured_content=data.get("structured_content"),
        meta=data.get("meta"),
    )


# ── Journal ───────────────────────────────────────────────────────────────────


@dataclass
class JournalEntry:
    key: str
    state: EffectState
    updated_at: float
    result: str | None = None

    def tool_result(self) -> ToolResult | None:
        return _load_result(self.result) if self.result is not None else None


class EffectJournal:
    """SQLite effects journal with single-process ownership.

    Parameters
    ----------
    path:
        SQLite database file.  ``<path>.lock`` is used for the owner lock.
    replay_window_seconds:
        How long a ``DONE`` result is replayed for identical calls.
        ``None`` (default) replays forever; after the window an identical
        call is treated as a new effect.
    """

    def __init__(self, path: str | Path, *, replay_window_seconds: float | None = None) -> None:
        if fcntl is None:  # pragma: no cover
            raise RuntimeError("EffectJournal requires a POSIX platform (fcntl)")
        self.path = Path(path)
        self.replay_window_seconds = replay_window_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock_fd: int | None = os.open(
            f"{self.path}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise RuntimeError(f"effects journal {self.path} is owned by another process") from None
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self._db: sqlite3.Connection | None = sqlite3.connect(self.path, isolation_level=None)
        self._db.executescript(
            """
            PRAGMA journal_mode=DELETE;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS effects(
                key TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                reply_id TEXT UNIQUE,
                result TEXT,
                updated_at REAL NOT NULL
            );
            UPDATE effects SET state='UNKNOWN' WHERE state='STARTED';
            UPDATE effects SET state='DENIED' WHERE state='PENDING';
            """
        )

    # ── internals ─────────────────────────────────────────────────────────

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("effects journal is closed")
        return self._db

    def _set(self, key: str, state: EffectState, *, expect: tuple[EffectState, ...]) -> bool:
        marks = ",".join("?" * len(expect))
        cur = self.db.execute(
            f"UPDATE effects SET state=?, updated_at=? WHERE key=? AND state IN ({marks})",
            (state, time.time(), key, *expect),
        )
        return cur.rowcount == 1

    # ── public API ────────────────────────────────────────────────────────

    def get(self, key: str) -> JournalEntry | None:
        row = self.db.execute(
            "SELECT key, state, updated_at, result FROM effects WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        return JournalEntry(key=row[0], state=EffectState(row[1]), updated_at=row[2], result=row[3])

    def begin(self, key: str) -> tuple[JournalEntry, bool]:
        """Claim *key* for a new effect.

        Returns ``(entry, fresh)``.  ``fresh`` is ``True`` when the key is now
        ``PENDING`` and the caller may seek approval.  Otherwise ``entry``
        holds the existing state (``DONE`` → replay its result; ``PENDING``,
        ``STARTED`` or ``UNKNOWN`` → refuse, never retry).
        """
        now = time.time()
        old = self.get(key)
        reusable = old is not None and (
            old.state is EffectState.DENIED
            or (
                old.state is EffectState.DONE
                and self.replay_window_seconds is not None
                and now - old.updated_at > self.replay_window_seconds
            )
        )
        if old is not None and not reusable:
            return old, False
        self.db.execute(
            "INSERT INTO effects(key, state, reply_id, result, updated_at) VALUES(?,?,NULL,NULL,?)"
            " ON CONFLICT(key) DO UPDATE SET state=excluded.state, reply_id=NULL,"
            " result=NULL, updated_at=excluded.updated_at",
            (key, EffectState.PENDING, now),
        )
        return JournalEntry(key, EffectState.PENDING, now), True

    def start(self, key: str, reply_id: str | None = None) -> None:
        """``PENDING`` → ``STARTED``; binds and consumes *reply_id* once."""
        try:
            cur = self.db.execute(
                "UPDATE effects SET state=?, reply_id=?, updated_at=? WHERE key=? AND state=?",
                (EffectState.STARTED, reply_id, time.time(), key, EffectState.PENDING),
            )
        except sqlite3.IntegrityError:
            raise RuntimeError("approval reply already used for another effect") from None
        if cur.rowcount != 1:
            raise RuntimeError("effect is not pending")

    def finish(self, key: str, result: ToolResult) -> None:
        """``STARTED`` → ``DONE`` and store *result* for replay."""
        cur = self.db.execute(
            "UPDATE effects SET state=?, result=?, updated_at=? WHERE key=? AND state=?",
            (EffectState.DONE, _dump_result(result), time.time(), key, EffectState.STARTED),
        )
        if cur.rowcount != 1:
            raise RuntimeError("effect is not started")

    def deny(self, key: str) -> None:
        """``PENDING`` → ``DENIED`` (approval refused, expired or failed)."""
        self._set(key, EffectState.DENIED, expect=(EffectState.PENDING,))

    def mark_unknown(self, key: str) -> None:
        """``STARTED`` → ``UNKNOWN`` (outcome uncertain; never auto-retried)."""
        self._set(key, EffectState.UNKNOWN, expect=(EffectState.STARTED,))

    def resolve(self, key: str, *, executed: bool) -> None:
        """Operator reconciliation of an ``UNKNOWN`` effect.

        ``executed=True`` marks it ``DONE`` with no stored result (identical
        calls are then refused rather than replayed); ``False`` marks it
        ``DENIED`` so a fresh approval may run it again.
        """
        target = EffectState.DONE if executed else EffectState.DENIED
        if not self._set(key, target, expect=(EffectState.UNKNOWN,)):
            raise RuntimeError("effect is not UNKNOWN")

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def __enter__(self) -> EffectJournal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
