"""Strict approval binding for :class:`~mcp_extras.engines.WAHAEngine`.

When ``WAHAEngine(strict_binding=True)`` is used, a decision counts only if
it is bound to the exact outstanding prompt:

* poll votes must reference the exact poll id the engine sent, choose
  exactly one of ``Approve`` / ``Deny``, and the poll must be bot-authored;
* text replies must be exactly ``approve``/``approved``/``deny``/``denied``
  (case-insensitive), not forwarded, and — if quoting — quote the prompt;
* the event must come from the configured WAHA session, from the approver
  (after alias mapping), not from a group participant, inside the time
  window ``[prompt sent, prompt expiry]``;
* each reply id is accepted once (replays are ignored).

Inbound webhook events must be authenticated by the caller **before** they
reach :meth:`WAHAEngine.handle_event`; use :func:`verify_webhook_hmac`.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ApprovalBinding",
    "normalize_jid",
    "verify_webhook_hmac",
    "waha_message_id",
]

POLL_OPTIONS = ("Approve", "Deny")
_TEXT_DECISIONS = {"approve": True, "approved": True, "deny": False, "denied": False}
_CLOCK_SKEW = 5.0
_SERIALIZED_ID = re.compile(r"(true|false)_([^_]+)_(.+)")


def verify_webhook_hmac(
    body: bytes,
    signature: str | None,
    secret: str | bytes,
    algorithm: str = "sha512",
) -> bool:
    """Verify a WAHA webhook signature in constant time.

    WAHA sends the hex digest in ``X-Webhook-Hmac`` and the algorithm in
    ``X-Webhook-Hmac-Algorithm`` (``sha512``).  Pass the **raw** request
    body, before JSON parsing.
    """
    if not signature or not secret or algorithm not in hashlib.algorithms_guaranteed:
        return False
    key = secret.encode() if isinstance(secret, str) else secret
    expected = hmac.new(key, body, algorithm).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def normalize_jid(value: Any) -> str:
    """``15550000001:3@s.whatsapp.net`` → ``15550000001@c.us``."""
    text = re.sub(r":[0-9]+(?=@)", "", str(value or ""))
    return text.replace("@s.whatsapp.net", "@c.us")


def waha_message_id(data: Any) -> str | None:
    """Extract a message id from a WAHA receipt / event payload.

    Accepts a string id, ``{"id": "..."}``, ``{"id": {"_serialized": ...}}``
    or a raw NOWEB ``{"key": {"fromMe", "remoteJid", "id"}}`` receipt (which
    is rendered in WAHA's ``<fromMe>_<chat>_<id>`` serialized form).
    """
    if isinstance(data, str):
        value: Any = data
    elif isinstance(data, dict):
        value = data.get("id")
        if isinstance(value, dict):
            value = value.get("_serialized")
    else:
        return None
    if (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value.isprintable()
        and " " not in value
    ):
        return value
    key = data.get("key") if isinstance(data, dict) else None
    if isinstance(key, dict) and isinstance(key.get("id"), str) and key.get("remoteJid"):
        from_me = "true" if key.get("fromMe") is True else "false"
        return f"{from_me}_{normalize_jid(key['remoteJid'])}_{key['id']}"
    return None


@dataclass
class ApprovalBinding:
    """One outstanding prompt and the rules a decision must satisfy."""

    approver: str
    session: str
    prompt_id: str
    sent_at: float
    expires_at: float
    aliases: dict[str, str] = field(default_factory=dict)
    raw_prompt_id: str | None = None
    poll_id: str | None = None
    decision: bool | None = None
    reply_id: str | None = None

    def identity(self, value: Any) -> str:
        """Canonical sender identity (device suffix stripped, aliases applied)."""
        jid = normalize_jid(value)
        return self.aliases.get(jid, jid)

    def message_identity(self, value: Any) -> str | None:
        """Canonical message id, so alias forms of the same id compare equal."""
        ident = waha_message_id(value)
        match = _SERIALIZED_ID.fullmatch(ident or "")
        if not match:
            return ident
        return f"{match[1]}_{self.identity(match[2])}_{match[3]}"

    def evaluate(self, event: Any, consumed: set[str], now: float | None = None) -> bool:
        """Apply *event*; return ``True`` if it was accepted as the decision."""
        now = time.time() if now is None else now
        if self.decision is not None or now >= self.expires_at:
            return False
        if not isinstance(event, dict) or event.get("session") != self.session:
            return False
        kind = event.get("event")
        payload = event.get("payload")
        if kind not in ("message", "poll.vote") or not isinstance(payload, dict):
            return False
        item = payload.get("vote") if kind == "poll.vote" else payload
        if not isinstance(item, dict):
            return False

        # Who and when.
        if item.get("fromMe") is not False or item.get("participant"):
            return False
        if self.identity(item.get("from")) != self.approver:
            return False
        stamp = item.get("timestamp")
        if type(stamp) not in (int, float):
            return False
        stamp = stamp / 1000 if stamp > 100_000_000_000 else stamp
        if stamp < int(self.sent_at) or stamp > min(self.expires_at, now + _CLOCK_SKEW):
            return False
        reply_id = self.message_identity(item)
        if not reply_id or reply_id in consumed:
            return False

        # What.
        if kind == "poll.vote":
            decision = self._poll_decision(payload.get("poll"), item)
        else:
            decision = self._text_decision(item)
        if decision is None:
            return False
        consumed.add(reply_id)
        self.reply_id = reply_id
        self.decision = decision
        return True

    def _poll_decision(self, poll: Any, vote: dict) -> bool | None:
        if not self.poll_id or not isinstance(poll, dict) or poll.get("fromMe") is not True:
            return None
        if self.message_identity(poll) != self.poll_id:
            return None
        choices = vote.get("selectedOptions")
        if not isinstance(choices, list) or len(choices) != 1 or choices[0] not in POLL_OPTIONS:
            return None
        return choices[0] == "Approve"

    def _text_decision(self, item: dict) -> bool | None:
        body = item.get("body")
        if not isinstance(body, str):
            return None
        decision = _TEXT_DECISIONS.get(body.strip().casefold())
        if decision is None:
            return None
        raw = item.get("_data") if isinstance(item.get("_data"), dict) else {}
        if (
            item.get("isForwarded")
            or item.get("forwarded")
            or raw.get("isForwarded")
            or raw.get("forwardingScore")
        ):
            return None
        quote = item.get("replyTo") or item.get("reply_to")
        if quote:
            quoted = self.message_identity(quote)
            allowed = {self.prompt_id, self.raw_prompt_id, self.poll_id} - {None}
            if quoted not in allowed:
                return None
        return decision
