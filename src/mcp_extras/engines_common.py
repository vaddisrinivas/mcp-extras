"""Shared helpers for push-notification approval engines (ntfy, Telegram, Slack).

Kept separate from :mod:`mcp_extras.engines` so channel engines can evolve
independently of the core engine module.
"""

from __future__ import annotations

import json
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engines import ApprovalContext

_RISK_MARK = {"high": "🔴", "medium": "🟡", "low": "🟢", "unknown": "⚪"}


def new_nonce() -> str:
    """Return a fresh, URL-safe, single-use random nonce (128 bits)."""
    return secrets.token_urlsafe(16)


def truncate_args(args: dict, limit: int = 500) -> str:
    """Serialize *args* as compact JSON, truncated to *limit* characters."""
    if not args:
        return ""
    try:
        text = json.dumps(args, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(args)
    if len(text) > limit:
        text = text[: max(limit - 1, 0)] + "…"
    return text


def build_plain_message(ctx: ApprovalContext, args_limit: int = 500) -> str:
    """Plain-text approval prompt: tool, server, risk, reason and truncated args."""
    mark = _RISK_MARK.get(ctx.risk, "⚪")
    lines = [
        f"Approval required {mark} {ctx.risk.upper()} RISK",
        f"Server: {ctx.server_name}",
        f"Tool: {ctx.tool_name}",
    ]
    if ctx.description:
        lines.append(f"About: {ctx.description[:200]}")
    if ctx.reason:
        lines.append(f"Reason: {ctx.reason[:200]}")
    args = truncate_args(ctx.args, args_limit)
    if args:
        lines.append(f"Args: {args}")
    return "\n".join(lines)


def log(engine: str, message: str) -> None:
    """Log to stderr with the proxy prefix.  Never pass secrets here."""
    import sys

    print(f"[approval-proxy] {engine}: {message}", file=sys.stderr)


def describe_error(exc: BaseException) -> str:
    """Describe an exception without echoing URLs or bodies (which may hold secrets)."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return f"{type(exc).__name__} (HTTP {status})"
    return type(exc).__name__
