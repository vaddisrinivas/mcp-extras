"""Slack approval engine — incoming-webhook prompt with Approve / Deny buttons.

Notification
    The prompt is posted through a Slack **incoming webhook** as a Block Kit
    message with two buttons (``action_id`` ``mcp_approve`` / ``mcp_deny``,
    ``value`` = single-use nonce).

Decision path — pick one
    **Socket Mode** (no public endpoint): pass an app-level token
    (``xapp-...``, scope ``connections:write``) and enable Socket Mode +
    Interactivity in the Slack app.  The engine opens a websocket while a
    request is pending, acks envelopes and resolves button presses itself.

    **HTTP interactivity** (you host the endpoint): point the app's
    Interactivity Request URL at your server, verify each request with
    :func:`verify_slack_signature`, decode it with
    :func:`parse_interaction_body` and pass the payload to
    :meth:`SlackEngine.handle_interaction`.

Only presses whose ``user.id`` is in ``allowed_user_ids`` (when set) and whose
nonce is pending are accepted; the original message is then replaced via the
payload's ``response_url`` to show the outcome.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs

from .engines import ApprovalContext, ApprovalEngine
from .engines_common import build_plain_message, describe_error, log, new_nonce

_NAME = "SlackEngine"
_APPROVE = "mcp_approve"
_DENY = "mcp_deny"
_RESPONSE_URL_PREFIX = "https://hooks.slack.com/"
_CONNECTIONS_OPEN = "https://slack.com/api/apps.connections.open"


def verify_slack_signature(
    signing_secret: str,
    timestamp: str,
    body: bytes,
    signature: str,
    *,
    now: float | None = None,
    tolerance: float = 300.0,
) -> bool:
    """Verify Slack's ``X-Slack-Signature`` header (v0 HMAC-SHA256).

    Pass the raw request body plus the ``X-Slack-Request-Timestamp`` and
    ``X-Slack-Signature`` header values.  Rejects requests older than
    *tolerance* seconds (replay protection).
    """
    if not signing_secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_interaction_body(body: bytes | str) -> dict:
    """Decode an interactivity request body (``payload=<url-encoded JSON>``)."""
    text = body.decode() if isinstance(body, bytes) else body
    values = parse_qs(text).get("payload")
    if not values:
        raise ValueError("missing payload field")
    data = json.loads(values[0])
    if not isinstance(data, dict):
        raise ValueError("payload is not a JSON object")
    return data


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackEngine(ApprovalEngine):
    """Approve tool calls from Slack buttons.

    Parameters
    ----------
    webhook_url:
        Incoming webhook URL (``https://hooks.slack.com/services/...``).  Secret.
    allowed_user_ids:
        Slack user ids (``U...``) allowed to decide.  Empty = anyone who can
        see the message.  Strongly recommended.
    app_token:
        Optional app-level token (``xapp-...``) to receive presses via Socket
        Mode.  Without it, feed presses to :meth:`handle_interaction`.
    timeout:
        Seconds to wait for a decision.  Returns ``None`` on timeout.
    """

    def __init__(
        self,
        webhook_url: str,
        allowed_user_ids: list[str] | None = None,
        app_token: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not webhook_url:
            raise ValueError("SlackEngine requires webhook_url")
        self._webhook_url = webhook_url
        self.allowed_user_ids = {str(u) for u in (allowed_user_ids or [])}
        self._app_token = app_token or None
        self.timeout = timeout
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._socket_task: asyncio.Task[None] | None = None
        self._nonce_factory = new_nonce

    def __repr__(self) -> str:  # never leak secrets
        return f"SlackEngine(socket_mode={self._app_token is not None})"

    def build_payload(self, ctx: ApprovalContext, nonce: str) -> dict[str, Any]:
        """Incoming-webhook body with the prompt and Approve / Deny buttons."""
        text = _escape(build_plain_message(ctx, args_limit=500))
        summary = f"Approval required: {ctx.tool_name} on {ctx.server_name}"
        return {
            "text": _escape(summary),
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {
                    "type": "actions",
                    "block_id": "mcp_approval",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": _APPROVE,
                            "style": "primary",
                            "text": {"type": "plain_text", "text": "Approve"},
                            "value": nonce,
                        },
                        {
                            "type": "button",
                            "action_id": _DENY,
                            "style": "danger",
                            "text": {"type": "plain_text", "text": "Deny"},
                            "value": nonce,
                        },
                    ],
                },
            ],
        }

    async def request_approval(self, ctx: ApprovalContext) -> bool | None:
        import httpx

        nonce = self._nonce_factory()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending[nonce] = fut
        try:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(self._webhook_url, json=self.build_payload(ctx, nonce))
                    resp.raise_for_status()
            except Exception as exc:
                log(_NAME, f"webhook post failed for `{ctx.tool_name}`: {describe_error(exc)}")
                return None
            log(_NAME, f"approval request posted for `{ctx.tool_name}`")
            self._ensure_socket_mode()
            try:
                decision = await asyncio.wait_for(asyncio.shield(fut), timeout=self.timeout)
            except TimeoutError:
                log(_NAME, f"timeout for `{ctx.tool_name}`")
                return None
            log(_NAME, f"{'approved' if decision else 'denied'} `{ctx.tool_name}`")
            return decision
        finally:
            self._pending.pop(nonce, None)  # nonce is single-use
            if not fut.done():
                fut.cancel()
            if not self._pending:
                await self._stop_socket_mode()

    # ── Decision path ────────────────────────────────────────────────────────

    async def handle_interaction(self, payload: dict) -> bool:
        """Apply a ``block_actions`` payload.  Returns True if it decided a request.

        Call this from your interactivity endpoint *after*
        :func:`verify_slack_signature` succeeds.
        """
        if payload.get("type") != "block_actions":
            return False
        user = str((payload.get("user") or {}).get("id", ""))
        if self.allowed_user_ids and user not in self.allowed_user_ids:
            log(_NAME, "ignored button press from unauthorized user")
            return False
        for action in payload.get("actions") or []:
            action_id = action.get("action_id")
            if action_id not in (_APPROVE, _DENY):
                continue
            fut = self._pending.get(str(action.get("value", "")))
            if fut is None or fut.done():
                continue  # stale or unknown nonce
            decision = action_id == _APPROVE
            fut.set_result(decision)
            self._pending.pop(str(action.get("value", "")), None)
            await self._update_message(payload.get("response_url"), decision, user)
            return True
        return False

    async def _update_message(self, response_url: Any, decision: bool, user: str) -> None:
        if not isinstance(response_url, str) or not response_url.startswith(_RESPONSE_URL_PREFIX):
            return
        import httpx

        verdict = "Approved" if decision else "Denied"
        mention = f" by <@{user}>" if user else ""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    response_url,
                    json={"replace_original": True, "text": f"{verdict}{mention}"},
                )
        except Exception as exc:
            log(_NAME, f"response_url update failed: {describe_error(exc)}")

    # ── Socket Mode ──────────────────────────────────────────────────────────

    async def handle_socket_message(
        self, raw: str | bytes, send: Callable[[str], Awaitable[Any]]
    ) -> bool:
        """Process one Socket Mode frame: ack it, apply interactive payloads.

        Returns False when Slack asks the client to disconnect.
        """
        try:
            envelope = json.loads(raw)
        except ValueError:
            return True
        if not isinstance(envelope, dict):
            return True
        envelope_id = envelope.get("envelope_id")
        if envelope_id:
            await send(json.dumps({"envelope_id": envelope_id}))
        kind = envelope.get("type")
        if kind == "disconnect":
            return False
        if kind == "interactive" and isinstance(envelope.get("payload"), dict):
            await self.handle_interaction(envelope["payload"])
        return True

    def _ensure_socket_mode(self) -> None:
        if self._app_token is None:
            return
        if self._socket_task is None or self._socket_task.done():
            self._socket_task = asyncio.create_task(self._socket_mode_loop())

    async def _stop_socket_mode(self) -> None:
        task, self._socket_task = self._socket_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _socket_mode_loop(self) -> None:  # pragma: no cover - network loop
        import httpx
        from websockets.asyncio.client import connect

        while self._pending:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        _CONNECTIONS_OPEN,
                        headers={"Authorization": f"Bearer {self._app_token}"},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                if not data.get("ok") or not data.get("url"):
                    raise RuntimeError("apps.connections.open returned ok=false")
                async with connect(data["url"]) as ws:
                    while self._pending:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except TimeoutError:
                            continue
                        if not await self.handle_socket_message(raw, ws.send):
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(_NAME, f"socket mode error: {describe_error(exc)}")
                await asyncio.sleep(2.0)
