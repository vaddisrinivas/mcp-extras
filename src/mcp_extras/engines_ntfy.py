"""ntfy approval engine — push notification with Approve / Deny buttons.

Flow
----
1. Publish the approval prompt to ``topic`` on an ntfy server (self-hosted or
   https://ntfy.sh) with two ``http`` action buttons.
2. Tapping a button makes the phone ``POST`` ``approve:<nonce>`` or
   ``deny:<nonce>`` to ``reply_topic`` on the same server.
3. The engine polls ``reply_topic`` (``/json?poll=1&since=...``) until it sees
   its own nonce or the timeout elapses.

Security notes
--------------
ntfy messages carry no sender identity: whoever can publish to
``reply_topic`` with a valid nonce decides.  The nonce is 128-bit random and
single-use, but it is visible to every subscriber of ``topic``.  Use
access-controlled topics (``auth_token``) or long unguessable topic names.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from .engines import ApprovalContext, ApprovalEngine
from .engines_common import build_plain_message, describe_error, log, new_nonce

_NAME = "NtfyEngine"


class NtfyEngine(ApprovalEngine):
    """Approve tool calls from ntfy push notifications.

    Parameters
    ----------
    topic:
        Topic the approval prompt is published to (the one your phone subscribes to).
    server_url:
        ntfy base URL (default ``https://ntfy.sh``).
    reply_topic:
        Topic decisions are posted to (default ``<topic>-reply``).
    auth_token:
        Optional ntfy access token (``tk_...``) sent as ``Authorization: Bearer``.
    include_auth_in_actions:
        Also attach the token to the action buttons so the phone can publish
        to a protected ``reply_topic`` (default ``True`` when a token is set).
        The token then travels inside the notification payload.
    timeout:
        Seconds to wait for a decision.  Returns ``None`` on timeout.
    poll_interval:
        Seconds between polls of ``reply_topic``.
    priority:
        ntfy priority 1-5 (default 4 = high).
    """

    def __init__(
        self,
        topic: str,
        server_url: str = "https://ntfy.sh",
        reply_topic: str | None = None,
        auth_token: str | None = None,
        include_auth_in_actions: bool = True,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        priority: int = 4,
    ) -> None:
        if not topic:
            raise ValueError("NtfyEngine requires a topic")
        self.topic = topic
        self.server_url = server_url.rstrip("/")
        self.reply_topic = reply_topic or f"{topic}-reply"
        if self.reply_topic == self.topic:
            raise ValueError("NtfyEngine reply_topic must differ from topic")
        self._auth_token = auth_token or None
        self.include_auth_in_actions = include_auth_in_actions
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.priority = priority
        self._nonce_factory = new_nonce

    def __repr__(self) -> str:  # never leak the token
        return f"NtfyEngine(server_url={self.server_url!r}, topic={self.topic!r})"

    def _headers(self) -> dict[str, str]:
        if self._auth_token:
            return {"Authorization": f"Bearer {self._auth_token}"}
        return {}

    def _action(self, label: str, verb: str, nonce: str) -> dict[str, Any]:
        action: dict[str, Any] = {
            "action": "http",
            "label": label,
            "url": f"{self.server_url}/{self.reply_topic}",
            "method": "POST",
            "body": f"{verb}:{nonce}",
            "clear": True,
        }
        if self._auth_token and self.include_auth_in_actions:
            action["headers"] = {"Authorization": f"Bearer {self._auth_token}"}
        return action

    def build_payload(self, ctx: ApprovalContext, nonce: str) -> dict[str, Any]:
        """JSON body for ntfy's ``POST /`` publish endpoint."""
        return {
            "topic": self.topic,
            "title": f"Approve {ctx.tool_name}? ({ctx.server_name})",
            "message": build_plain_message(ctx, args_limit=400),
            "priority": self.priority,
            "tags": ["lock", ctx.risk],
            "actions": [
                self._action("Approve", "approve", nonce),
                self._action("Deny", "deny", nonce),
            ],
        }

    @staticmethod
    def parse_decision(body: str, nonce: str) -> bool | None:
        """Return True/False if *body* is a decision for *nonce*, else None."""
        verb, sep, value = body.strip().partition(":")
        if not sep or value != nonce:
            return None
        verb = verb.lower()
        if verb == "approve":
            return True
        if verb == "deny":
            return False
        return None

    async def request_approval(self, ctx: ApprovalContext) -> bool | None:
        import httpx

        nonce = self._nonce_factory()
        # Small skew allowance; stale messages never match a fresh nonce anyway.
        since = int(time.time()) - 5
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                resp = await client.post(
                    f"{self.server_url}/",
                    json=self.build_payload(ctx, nonce),
                    headers=self._headers(),
                )
                resp.raise_for_status()
            except Exception as exc:
                log(_NAME, f"publish failed for `{ctx.tool_name}`: {describe_error(exc)}")
                return None
            log(_NAME, f"approval request published for `{ctx.tool_name}`")

            poll_url = f"{self.server_url}/{self.reply_topic}/json"
            while True:
                try:
                    resp = await client.get(
                        poll_url,
                        params={"poll": "1", "since": str(since)},
                        headers=self._headers(),
                    )
                    resp.raise_for_status()
                    for line in resp.text.splitlines():
                        decision = self._decision_from_line(line, nonce)
                        if decision is not None:
                            verdict = "approved" if decision else "denied"
                            log(_NAME, f"{verdict} `{ctx.tool_name}`")
                            return decision
                except Exception as exc:
                    log(_NAME, f"poll error: {describe_error(exc)}")

                remaining = deadline - loop.time()
                if remaining <= 0:
                    log(_NAME, f"timeout for `{ctx.tool_name}`")
                    return None
                await asyncio.sleep(min(self.poll_interval, remaining))

    def _decision_from_line(self, line: str, nonce: str) -> bool | None:
        line = line.strip()
        if not line:
            return None
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if not isinstance(event, dict) or event.get("event") != "message":
            return None
        return self.parse_decision(str(event.get("message", "")), nonce)
