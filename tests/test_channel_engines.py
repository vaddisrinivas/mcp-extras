"""Tests for the ntfy / Telegram / Slack approval engines (mocked HTTP)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from urllib.parse import quote

import pytest

from mcp_extras.config import _parse_proxy_config, build_channel_engine
from mcp_extras.engines import ApprovalContext
from mcp_extras.engines_common import build_plain_message, new_nonce, truncate_args
from mcp_extras.engines_ntfy import NtfyEngine
from mcp_extras.engines_slack import (
    SlackEngine,
    parse_interaction_body,
    verify_slack_signature,
)
from mcp_extras.engines_telegram import TelegramEngine

# Synthetic secrets only.
NTFY_TOKEN = "tk_testtoken000000000000000000"
TG_TOKEN = "123456:TEST-token-abc"
TG_BASE = f"https://api.telegram.org/bot{TG_TOKEN}"
SLACK_HOOK = "https://hooks.slack.com/services/T000/B000/XXXXTEST"
RESPONSE_URL = "https://hooks.slack.com/actions/T000/1/RESPTEST"


def _ctx(**kw) -> ApprovalContext:
    base = {
        "server_name": "files",
        "tool_name": "delete_file",
        "args": {"path": "/tmp/example.txt"},
        "risk": "high",
    }
    base.update(kw)
    return ApprovalContext(**base)


# ── common helpers ───────────────────────────────────────────────────────────


def test_nonce_is_random_and_urlsafe():
    a, b = new_nonce(), new_nonce()
    assert a != b
    assert re.fullmatch(r"[A-Za-z0-9_-]{20,}", a)


def test_plain_message_contains_tool_server_risk_and_truncated_args():
    msg = build_plain_message(_ctx(args={"blob": "x" * 2000}), args_limit=100)
    assert "delete_file" in msg and "files" in msg and "HIGH" in msg
    assert "…" in msg
    assert len(truncate_args({"blob": "x" * 2000}, 100)) == 100


# ── ntfy ─────────────────────────────────────────────────────────────────────

NTFY_POLL = re.compile(r"https://ntfy\.example\.test/approvals-reply/json\?.*")


def _ntfy(**kw) -> NtfyEngine:
    engine = NtfyEngine(
        topic="approvals",
        server_url="https://ntfy.example.test",
        auth_token=NTFY_TOKEN,
        poll_interval=0,
        **kw,
    )
    engine._nonce_factory = lambda: "n1"
    return engine


def _ndjson(*messages: str) -> str:
    lines = [json.dumps({"event": "open"})]
    lines += [json.dumps({"event": "message", "message": m}) for m in messages]
    return "\n".join(lines) + "\n"


async def test_ntfy_approve(httpx_mock, capsys):
    httpx_mock.add_response(method="POST", url="https://ntfy.example.test/", json={"id": "x"})
    httpx_mock.add_response(
        method="GET", url=NTFY_POLL, text=_ndjson("approve:old-nonce", "approve:n1")
    )
    assert await _ntfy(timeout=5).request_approval(_ctx()) is True

    publish = httpx_mock.get_requests(method="POST")[0]
    body = json.loads(publish.content)
    assert body["topic"] == "approvals"
    assert [a["body"] for a in body["actions"]] == ["approve:n1", "deny:n1"]
    assert body["actions"][0]["url"] == "https://ntfy.example.test/approvals-reply"
    assert publish.headers["Authorization"] == f"Bearer {NTFY_TOKEN}"
    assert "delete_file" in body["message"]
    assert NTFY_TOKEN not in capsys.readouterr().err


async def test_ntfy_deny(httpx_mock):
    httpx_mock.add_response(method="POST", url="https://ntfy.example.test/", json={"id": "x"})
    httpx_mock.add_response(method="GET", url=NTFY_POLL, text=_ndjson("deny:n1"))
    assert await _ntfy(timeout=5).request_approval(_ctx()) is False


async def test_ntfy_timeout_ignores_stale_and_garbage(httpx_mock):
    httpx_mock.add_response(method="POST", url="https://ntfy.example.test/", json={"id": "x"})
    httpx_mock.add_response(
        method="GET",
        url=NTFY_POLL,
        text=_ndjson("approve:old", "approve:n1x", "yes", "approve") + "not-json\n",
        is_reusable=True,
    )
    assert await _ntfy(timeout=0).request_approval(_ctx()) is None


async def test_ntfy_publish_failure_returns_none(httpx_mock):
    httpx_mock.add_response(method="POST", url="https://ntfy.example.test/", status_code=403)
    assert await _ntfy(timeout=5).request_approval(_ctx()) is None


def test_ntfy_parse_decision_and_validation():
    assert NtfyEngine.parse_decision("APPROVE:abc", "abc") is True
    assert NtfyEngine.parse_decision("deny:abc", "abc") is False
    assert NtfyEngine.parse_decision("approve:abd", "abc") is None
    assert NtfyEngine.parse_decision("maybe:abc", "abc") is None
    with pytest.raises(ValueError):
        NtfyEngine(topic="")
    with pytest.raises(ValueError):
        NtfyEngine(topic="t", reply_topic="t")
    assert NTFY_TOKEN not in repr(NtfyEngine(topic="t", auth_token=NTFY_TOKEN))


def test_ntfy_actions_without_token_have_no_headers():
    engine = NtfyEngine(topic="t")
    payload = engine.build_payload(_ctx(), "n")
    assert all("headers" not in a for a in payload["actions"])


# ── Telegram ─────────────────────────────────────────────────────────────────


def _tg(**kw) -> TelegramEngine:
    engine = TelegramEngine(bot_token=TG_TOKEN, chat_id=-1001, **kw)
    engine._nonce_factory = lambda: "n1"
    return engine


def _cb(qid: str, data: str, chat: int = -1001, user: int = 42) -> dict:
    return {
        "id": qid,
        "from": {"id": user},
        "message": {"message_id": 7, "chat": {"id": chat}},
        "data": data,
    }


def _tg_common(httpx_mock):
    httpx_mock.add_response(
        url=f"{TG_BASE}/sendMessage", json={"ok": True, "result": {"message_id": 7}}
    )
    httpx_mock.add_response(
        url=f"{TG_BASE}/answerCallbackQuery",
        json={"ok": True, "result": True},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(
        url=f"{TG_BASE}/editMessageText", json={"ok": True, "result": {}}, is_reusable=True
    )


async def test_telegram_approve_ignores_wrong_chat_user_and_stale(httpx_mock, capsys):
    _tg_common(httpx_mock)
    updates = [
        {"update_id": 10, "callback_query": _cb("q1", "a:n1", chat=-999)},
        {"update_id": 11, "callback_query": _cb("q2", "a:n1", user=7)},
        {"update_id": 12, "callback_query": _cb("q3", "a:stale")},
        {"update_id": 13, "callback_query": _cb("q4", "a:n1")},
    ]
    httpx_mock.add_response(url=f"{TG_BASE}/getUpdates", json={"ok": True, "result": updates})

    engine = _tg(allowed_user_ids=[42], timeout=5)
    assert await engine.request_approval(_ctx()) is True
    assert engine._offset == 14
    assert engine._pending == {}

    sent = json.loads(httpx_mock.get_requests(url=f"{TG_BASE}/sendMessage")[0].content)
    buttons = sent["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == ["a:n1", "d:n1"]
    assert sent["chat_id"] == "-1001"

    answers = [
        json.loads(r.content) for r in httpx_mock.get_requests(url=f"{TG_BASE}/answerCallbackQuery")
    ]
    assert [a["text"] for a in answers] == [
        "Not authorized",
        "Not authorized",
        "This request has expired",
        "Approved",
    ]
    edit = json.loads(httpx_mock.get_requests(url=f"{TG_BASE}/editMessageText")[0].content)
    assert "Approved" in edit["text"]
    assert TG_TOKEN not in capsys.readouterr().err


async def test_telegram_deny(httpx_mock):
    _tg_common(httpx_mock)
    httpx_mock.add_response(
        url=f"{TG_BASE}/getUpdates",
        json={"ok": True, "result": [{"update_id": 1, "callback_query": _cb("q", "d:n1")}]},
    )
    assert await _tg(timeout=5).request_approval(_ctx()) is False


async def test_telegram_timeout_returns_none_and_edits(httpx_mock):
    _tg_common(httpx_mock)
    assert await _tg(timeout=0).request_approval(_ctx()) is None
    edit = json.loads(httpx_mock.get_requests(url=f"{TG_BASE}/editMessageText")[0].content)
    assert "Timed out" in edit["text"]


async def test_telegram_send_failure_logs_no_token(httpx_mock, capsys):
    httpx_mock.add_response(url=f"{TG_BASE}/sendMessage", status_code=401)
    assert await _tg(timeout=5).request_approval(_ctx()) is None
    err = capsys.readouterr().err
    assert "HTTP 401" in err and TG_TOKEN not in err


def test_telegram_validation():
    with pytest.raises(ValueError):
        TelegramEngine(bot_token="", chat_id=1)
    with pytest.raises(ValueError):
        TelegramEngine(bot_token=TG_TOKEN, chat_id="")
    assert TG_TOKEN not in repr(TelegramEngine(bot_token=TG_TOKEN, chat_id=1))


# ── Slack ────────────────────────────────────────────────────────────────────


def _slack(**kw) -> SlackEngine:
    engine = SlackEngine(webhook_url=SLACK_HOOK, **kw)
    engine._nonce_factory = lambda: "n1"
    return engine


def _press(action_id: str, nonce: str, user: str = "U_ALLOWED") -> dict:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "response_url": RESPONSE_URL,
        "actions": [{"action_id": action_id, "value": nonce}],
    }


async def _wait_pending(engine: SlackEngine) -> None:
    for _ in range(100):
        if engine._pending:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("request never became pending")


async def test_slack_approve_via_handle_interaction(httpx_mock):
    httpx_mock.add_response(method="POST", url=SLACK_HOOK, text="ok")
    httpx_mock.add_response(method="POST", url=RESPONSE_URL, text="ok")
    engine = _slack(allowed_user_ids=["U_ALLOWED"], timeout=5)

    task = asyncio.create_task(engine.request_approval(_ctx()))
    await _wait_pending(engine)
    assert await engine.handle_interaction(_press("mcp_approve", "n1", user="U_OTHER")) is False
    assert await engine.handle_interaction(_press("mcp_approve", "stale")) is False
    assert await engine.handle_interaction({"type": "view_submission"}) is False
    assert await engine.handle_interaction(_press("mcp_approve", "n1")) is True
    assert await task is True
    # nonce is single-use
    assert await engine.handle_interaction(_press("mcp_deny", "n1")) is False

    posted = json.loads(httpx_mock.get_requests(url=SLACK_HOOK)[0].content)
    values = [e["value"] for e in posted["blocks"][1]["elements"]]
    assert values == ["n1", "n1"]
    assert "delete_file" in posted["blocks"][0]["text"]["text"]
    update = json.loads(httpx_mock.get_requests(url=RESPONSE_URL)[0].content)
    assert update["replace_original"] is True and "Approved" in update["text"]


async def test_slack_deny_via_socket_mode_envelope(httpx_mock):
    httpx_mock.add_response(method="POST", url=SLACK_HOOK, text="ok")
    httpx_mock.add_response(method="POST", url=RESPONSE_URL, text="ok")
    engine = _slack(timeout=5)  # no app_token: socket loop not started
    sent: list[str] = []

    async def send(frame: str) -> None:
        sent.append(frame)

    task = asyncio.create_task(engine.request_approval(_ctx()))
    await _wait_pending(engine)
    envelope = {"envelope_id": "e1", "type": "interactive", "payload": _press("mcp_deny", "n1")}
    assert await engine.handle_socket_message(json.dumps(envelope), send) is True
    assert await task is False
    assert json.loads(sent[0]) == {"envelope_id": "e1"}
    assert await engine.handle_socket_message(json.dumps({"type": "disconnect"}), send) is False
    assert await engine.handle_socket_message("not json", send) is True


async def test_slack_timeout_returns_none(httpx_mock):
    httpx_mock.add_response(method="POST", url=SLACK_HOOK, text="ok")
    engine = _slack(timeout=0.05)
    assert await engine.request_approval(_ctx()) is None
    assert engine._pending == {}


async def test_slack_webhook_failure_returns_none(httpx_mock, capsys):
    httpx_mock.add_response(method="POST", url=SLACK_HOOK, status_code=500)
    assert await _slack(timeout=5).request_approval(_ctx()) is None
    assert SLACK_HOOK not in capsys.readouterr().err


async def test_slack_ignores_foreign_response_url(httpx_mock):
    httpx_mock.add_response(method="POST", url=SLACK_HOOK, text="ok")
    engine = _slack(timeout=5)
    task = asyncio.create_task(engine.request_approval(_ctx()))
    await _wait_pending(engine)
    press = _press("mcp_approve", "n1")
    press["response_url"] = "https://attacker.example.test/hook"
    assert await engine.handle_interaction(press) is True
    assert await task is True  # decided, but no request to the foreign URL


def test_slack_signature_verification():
    secret, ts, body = "signing-secret-test", "1700000000", b"payload=%7B%7D"
    sig = (
        "v0="
        + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    )
    assert verify_slack_signature(secret, ts, body, sig, now=1700000010) is True
    assert verify_slack_signature(secret, ts, body + b"x", sig, now=1700000010) is False
    assert verify_slack_signature("other", ts, body, sig, now=1700000010) is False
    assert verify_slack_signature(secret, ts, body, sig, now=1700009999) is False  # replay
    assert verify_slack_signature(secret, "nope", body, sig) is False
    assert verify_slack_signature("", ts, body, sig) is False


def test_slack_parse_interaction_body():
    payload = {"type": "block_actions", "actions": []}
    body = ("payload=" + quote(json.dumps(payload))).encode()
    assert parse_interaction_body(body) == payload
    with pytest.raises(ValueError):
        parse_interaction_body(b"foo=bar")


# ── config / CLI wiring ──────────────────────────────────────────────────────


def test_build_channel_engine_from_env():
    env = {
        "NTFY_TOPIC": "t1",
        "NTFY_TOKEN": NTFY_TOKEN,
        "TELEGRAM_BOT_TOKEN": TG_TOKEN,
        "TELEGRAM_CHAT_ID": "-1001",
        "TELEGRAM_ALLOWED_USER_IDS": "1, 2",
        "SLACK_WEBHOOK_URL": SLACK_HOOK,
        "SLACK_ALLOWED_USER_IDS": "U1",
    }
    ntfy = build_channel_engine("ntfy", {"serverUrl": "https://ntfy.example.test"}, env=env)
    assert isinstance(ntfy, NtfyEngine)
    assert ntfy.topic == "t1" and ntfy.server_url == "https://ntfy.example.test"
    assert ntfy._auth_token == NTFY_TOKEN

    tg = build_channel_engine("telegram", {"timeout": 9}, env=env)
    assert isinstance(tg, TelegramEngine)
    assert tg.allowed_user_ids == {"1", "2"} and tg.timeout == 9.0

    slack = build_channel_engine("slack", {}, env=env, default_timeout=33)
    assert isinstance(slack, SlackEngine)
    assert slack.allowed_user_ids == {"U1"} and slack.timeout == 33

    assert build_channel_engine("elicitation", {}, env={}) is None


def test_build_channel_engine_missing_required():
    with pytest.raises(ValueError, match="NTFY_TOPIC"):
        build_channel_engine("ntfy", {}, env={})
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        build_channel_engine("telegram", {"chatId": "1"}, env={})
    with pytest.raises(ValueError, match="SLACK_WEBHOOK_URL"):
        build_channel_engine("slack", {}, env={})
    with pytest.raises(ValueError):
        build_channel_engine("pager", {}, env={})


def test_proxy_config_engine_section():
    cfg = _parse_proxy_config({"engine": "ntfy", "engineOptions": {"topic": "t"}})
    assert cfg.engine == "ntfy" and cfg.engine_options == {"topic": "t"}
    assert _parse_proxy_config({}).engine == "elicitation"
    with pytest.raises(ValueError):
        _parse_proxy_config({"engine": "carrier-pigeon"})


def test_cli_help_lists_engine():
    from click.testing import CliRunner

    from mcp_extras.__main__ import main

    result = CliRunner().invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "--engine" in result.output and "telegram" in result.output
