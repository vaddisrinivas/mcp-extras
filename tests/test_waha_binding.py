"""Strict WAHA approval binding: polls, text fallback, replay/stale/foreign rejection."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from unittest.mock import patch

import httpx
import pytest

from mcp_extras.engines import ApprovalContext, WAHAEngine
from mcp_extras.waha_binding import (
    ApprovalBinding,
    normalize_jid,
    verify_webhook_hmac,
    waha_message_id,
)

OWNER = "15550000001@c.us"
OWNER_LID = "999000000001@lid"
STRANGER = "15550000003@c.us"
PROMPT = f"true_{OWNER}_PROMPT1"
POLL = f"true_{OWNER}_POLL1"


def _binding(**kw) -> ApprovalBinding:
    now = time.time()
    defaults = {
        "approver": OWNER,
        "session": "default",
        "prompt_id": PROMPT,
        "raw_prompt_id": "PROMPT1",
        "poll_id": POLL,
        "sent_at": now - 1,
        "expires_at": now + 60,
        "aliases": {OWNER_LID: OWNER},
    }
    defaults.update(kw)
    return ApprovalBinding(**defaults)


def _vote(option="Approve", vote_id="v1", poll_id=POLL, **vote_changes):
    vote = {
        "id": vote_id,
        "from": OWNER,
        "fromMe": False,
        "timestamp": int(time.time()),
        "selectedOptions": [option],
        **vote_changes,
    }
    return {
        "event": "poll.vote",
        "session": "default",
        "payload": {"vote": vote, "poll": {"id": poll_id, "fromMe": True, "to": OWNER}},
    }


def _text(body="approve", msg_id="m1", **changes):
    payload = {
        "id": msg_id,
        "from": OWNER,
        "fromMe": False,
        "timestamp": int(time.time()),
        "body": body,
        **changes,
    }
    return {"event": "message", "session": "default", "payload": payload}


# ── helpers ───────────────────────────────────────────────────────────────────


def test_hmac_verification():
    body = b'{"event":"message"}'
    sig = hmac.new(b"secret", body, hashlib.sha512).hexdigest()
    assert verify_webhook_hmac(body, sig, "secret")
    assert verify_webhook_hmac(body, sig.upper(), "secret")
    assert not verify_webhook_hmac(body + b" ", sig, "secret")
    assert not verify_webhook_hmac(body, sig, "other")
    assert not verify_webhook_hmac(body, None, "secret")
    assert not verify_webhook_hmac(body, sig, "")


def test_message_id_normalisation():
    assert normalize_jid("15550000001:7@s.whatsapp.net") == OWNER
    assert waha_message_id({"id": "abc"}) == "abc"
    assert waha_message_id({"id": {"_serialized": "xyz"}}) == "xyz"
    raw = {"key": {"fromMe": True, "remoteJid": "15550000001:4@s.whatsapp.net", "id": "ABC"}}
    assert waha_message_id(raw) == f"true_{OWNER}_ABC"
    assert waha_message_id({"id": "has space"}) is None
    assert waha_message_id(42) is None


# ── poll votes ────────────────────────────────────────────────────────────────


def test_valid_poll_vote_approves_once():
    b, consumed = _binding(), set()
    assert b.evaluate(_vote(), consumed)
    assert b.decision is True and b.reply_id == "v1"
    assert not b.evaluate(_vote("Deny", "v2"), consumed)  # already decided
    assert b.decision is True


def test_poll_deny():
    b = _binding()
    assert b.evaluate(_vote("Deny"), set())
    assert b.decision is False


def test_replayed_vote_rejected():
    consumed = {"v1"}
    b = _binding()
    assert not b.evaluate(_vote(), consumed)
    assert b.decision is None


@pytest.mark.parametrize(
    "event",
    [
        _vote(poll_id=f"true_{OWNER}_OLDPOLL"),  # stale/other poll
        _vote(**{"from": STRANGER}),  # foreign voter
        _vote(fromMe=True),  # bot's own vote
        _vote(participant=OWNER),  # group participant
        _vote(timestamp=1),  # before prompt
        _vote(timestamp=int(time.time()) + 3600),  # from the future
        _vote(option="Maybe"),
        {**_vote(), "session": "other"},  # foreign session
    ],
)
def test_bad_votes_rejected(event):
    b = _binding()
    assert not b.evaluate(event, set())
    assert b.decision is None


def test_multi_choice_vote_rejected():
    event = _vote()
    event["payload"]["vote"]["selectedOptions"] = ["Approve", "Deny"]
    assert not _binding().evaluate(event, set())


def test_poll_not_authored_by_bot_rejected():
    event = _vote()
    event["payload"]["poll"]["fromMe"] = False
    assert not _binding().evaluate(event, set())


def test_alias_identity_accepted_for_sender_and_poll_id():
    event = _vote(poll_id=f"true_{OWNER_LID}_POLL1", **{"from": OWNER_LID})
    assert _binding().evaluate(event, set())
    unknown_lid = _vote(**{"from": "999000000009@lid"})
    assert not _binding().evaluate(unknown_lid, set())


def test_expired_binding_rejects():
    b = _binding(expires_at=time.time() - 1, sent_at=time.time() - 10)
    assert not b.evaluate(_vote(timestamp=int(time.time()) - 5), set())


# ── text fallback ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body,decision", [("Approve", True), (" APPROVED ", True), ("deny", False)]
)
def test_text_decisions(body, decision):
    b = _binding()
    assert b.evaluate(_text(body), set())
    assert b.decision is decision


@pytest.mark.parametrize(
    "event",
    [
        _text("yes"),  # loose keywords don't count in strict mode
        _text("approve the meeting"),
        _text(isForwarded=True),
        _text(_data={"forwardingScore": 2}),
        _text(replyTo={"id": f"true_{OWNER}_OLDPROMPT"}),  # quotes another prompt
        _text(**{"from": STRANGER}),
        _text(timestamp=1),
    ],
)
def test_bad_text_rejected(event):
    assert not _binding().evaluate(event, set())


def test_text_quoting_prompt_accepted():
    assert _binding().evaluate(_text(replyTo={"id": PROMPT}), set())
    assert _binding().evaluate(_text(replyTo={"id": "PROMPT1"}), set())  # raw stanza id


# ── engine end-to-end ─────────────────────────────────────────────────────────


def _mock_waha(history: list | None = None, poll_ok: bool = True):
    real = httpx.AsyncClient
    sent: list[tuple[str, dict]] = []

    def handler(request: httpx.Request):
        if request.method == "POST":
            body = json.loads(request.content)
            sent.append((request.url.path, body))
            if request.url.path.endswith("sendText"):
                return httpx.Response(
                    200, json={"key": {"fromMe": True, "remoteJid": OWNER, "id": "PROMPT1"}}
                )
            if not poll_ok:
                return httpx.Response(500)
            return httpx.Response(200, json={"id": POLL})
        return httpx.Response(200, json=history or [])

    factory = patch(
        "httpx.AsyncClient",
        side_effect=lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return factory, sent


def _engine(**kw) -> WAHAEngine:
    kw.setdefault("timeout", 2)
    kw.setdefault("poll_interval", 0.01)
    return WAHAEngine(chat_id=OWNER, strict_binding=True, aliases={OWNER_LID: OWNER}, **kw)


async def test_engine_poll_vote_via_webhook():
    engine = _engine()
    ctx = ApprovalContext("srv", "send_text", {"chatId": "15550000002@c.us", "text": "full"})
    factory, sent = _mock_waha()
    with factory:
        task = asyncio.create_task(engine.request_approval(ctx))
        while engine._binding is None or engine._binding.poll_id is None:
            await asyncio.sleep(0.005)
        assert not engine.handle_event(_vote(**{"from": STRANGER}))
        assert engine.handle_event(_vote())
        assert await task is True
    assert ctx.reply_id == "v1"
    text_body = sent[0][1]["text"]
    assert '"text": "full"' in text_body  # full arguments shown
    assert sent[1][0].endswith("sendPoll")
    assert sent[1][1]["reply_to"] == PROMPT
    assert sent[1][1]["poll"]["options"] == ["Approve", "Deny"]
    assert not engine.handle_event(_vote())  # no pending prompt: replay ignored


async def test_engine_text_fallback_from_history_when_poll_fails():
    history = [
        {"id": "old", "from": OWNER, "fromMe": False, "timestamp": 1, "body": "approve"},
        {"id": "fwd", "from": OWNER, "fromMe": False, "timestamp": int(time.time()) + 1,
         "body": "approve", "isForwarded": True},
        {"id": "ok", "from": OWNER_LID, "fromMe": False, "timestamp": int(time.time()) + 1,
         "body": "Deny"},
    ]  # fmt: skip
    engine = _engine()
    ctx = ApprovalContext("srv", "send_text", {"text": "x"})
    factory, _ = _mock_waha(history=history, poll_ok=False)
    with factory:
        assert await engine.request_approval(ctx) is False
    assert ctx.reply_id == "ok"


async def test_engine_times_out_without_decision():
    engine = _engine(timeout=0.1)
    ctx = ApprovalContext("srv", "send_text", {"text": "x"})
    factory, _ = _mock_waha()
    with factory:
        assert await engine.request_approval(ctx) is False
    assert ctx.reply_id is None


async def test_engine_refuses_oversized_request():
    engine = _engine()
    ctx = ApprovalContext("srv", "send_text", {"text": "x" * 20000})
    assert await engine.request_approval(ctx) is False


async def test_engine_send_failure_is_indeterminate():
    real = httpx.AsyncClient
    with patch(
        "httpx.AsyncClient",
        side_effect=lambda **kw: real(
            transport=httpx.MockTransport(lambda r: httpx.Response(503)), **kw
        ),
    ):
        assert await _engine().request_approval(ApprovalContext("s", "t", {})) is None
