"""ApprovalMiddleware with the opt-in journal, policy and frozen arguments."""

from __future__ import annotations

import asyncio
import json

import mcp.types as mt
import pytest
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult

from mcp_extras import ApprovalMiddleware, ApprovalPolicy, AuditLogger, EffectJournal
from mcp_extras.engines import ApprovalContext, CallbackEngine
from mcp_extras.journal import EffectState, effect_key

TARGET = "15550000002@c.us"


class Harness:
    def __init__(self, tmp_path, *, policy=None, approve=True, journal=True, reply=None):
        self.tmp_path = tmp_path
        self.effects: list[dict] = []
        self.prompts: list[ApprovalContext] = []
        self.approve = approve
        self.reply = reply
        self.hook = None
        self.journal = EffectJournal(tmp_path / "effects.db") if journal else None

        async def decide(ctx: ApprovalContext):
            self.prompts.append(ctx)
            if self.hook:
                self.hook(ctx)
            ctx.reply_id = self.reply or f"reply-{len(self.prompts)}"
            return self.approve

        self.mw = ApprovalMiddleware(
            mode="all",
            engine=CallbackEngine(decide),
            audit=AuditLogger(None),
            server_name="srv",
            journal=self.journal,
            policy=policy,
            schema_revision="v1",
        )

    async def execute(self, context):
        self.effects.append(context.message.arguments)
        return ToolResult(content=f"done {len(self.effects)}")

    async def call(self, tool="send", args=None, execute=None):
        msg = mt.CallToolRequestParams(
            name=tool, arguments=args or {"chatId": TARGET, "text": "hi"}
        )
        ctx = MiddlewareContext(message=msg, fastmcp_context=None)
        return await self.mw.on_call_tool(ctx, execute or self.execute)

    def close(self):
        if self.journal:
            self.journal.close()


@pytest.fixture
def harness(tmp_path):
    h = Harness(tmp_path)
    yield h
    h.close()


async def test_idempotent_replay_executes_once(harness):
    first = await harness.call()
    second = await harness.call()
    assert not first.is_error and not second.is_error
    assert second.content[0].text == "done 1"
    assert len(harness.effects) == 1
    assert len(harness.prompts) == 1  # replay needs no second approval


async def test_denied_call_is_journaled_and_can_be_asked_again(harness):
    harness.approve = False
    assert (await harness.call()).is_error
    key = effect_key("srv", "send", {"chatId": TARGET, "text": "hi"}, "v1")
    assert harness.journal.get(key).state is EffectState.DENIED
    harness.approve = True
    assert not (await harness.call()).is_error
    assert len(harness.effects) == 1


async def test_restart_turns_started_into_unknown_and_never_retries(tmp_path):
    h = Harness(tmp_path)

    async def crash(context):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await h.call(execute=crash)
    h.close()

    h2 = Harness(tmp_path)
    try:
        result = await h2.call()
        assert result.is_error and "unknown" in result.content[0].text
        assert h2.effects == [] and h2.prompts == []
    finally:
        h2.close()


async def test_error_result_marks_unknown(harness):
    async def failing(context):
        return ToolResult(content="boom", is_error=True)

    await harness.call(execute=failing)
    result = await harness.call()
    assert result.is_error and "unknown" in result.content[0].text
    assert harness.effects == []


async def test_one_reply_cannot_authorise_two_effects(harness):
    harness.reply = "same-reply"
    assert not (await harness.call(args={"text": "a"})).is_error
    result = await harness.call(args={"text": "b"})
    assert result.is_error
    assert harness.effects == [{"text": "a"}]


async def test_frozen_args_dispatched_and_mutation_denied(harness):
    original = {"text": "hello", "nested": {"n": 1}}

    def mutate_source(ctx):
        original["nested"]["n"] = 999  # caller mutates after approval was asked

    harness.hook = mutate_source
    assert not (await harness.call(args=original)).is_error
    assert harness.effects == [{"text": "hello", "nested": {"n": 1}}]

    def mutate_approved(ctx):
        ctx.args["text"] = "tampered"  # engine tampers with the approved copy

    harness.hook = mutate_approved
    result = await harness.call(args={"text": "other"})
    assert result.is_error
    assert len(harness.effects) == 1


async def test_non_json_args_denied(harness):
    result = await harness.call(args={"x": float("nan")})
    assert result.is_error and harness.effects == []


def _write_policy(path, **changes):
    data = {
        "version": 1,
        "read_tools": ["read"],
        "standing_tools": ["send", "danger"],
        "denied_tools": ["danger"],
        "default": "approve",
        **changes,
    }
    path.write_text(json.dumps(data))
    path.chmod(0o600)


async def test_policy_read_standing_denied(tmp_path):
    policy = tmp_path / "policy.json"
    _write_policy(policy)
    h = Harness(tmp_path, policy=str(policy))
    try:
        assert not (await h.call("read", {"q": 1})).is_error
        assert not (await h.call("send")).is_error  # standing: no prompt
        assert not (await h.call("send")).is_error  # journal replay
        assert (await h.call("danger")).is_error  # denied beats standing
        assert not (await h.call("other")).is_error  # default approve
        assert len(h.prompts) == 1
        assert len(h.effects) == 3
    finally:
        h.close()


async def test_policy_rechecked_before_dispatch(tmp_path):
    policy = tmp_path / "policy.json"
    _write_policy(policy)
    h = Harness(tmp_path, policy=str(policy))
    h.hook = lambda ctx: _write_policy(policy, denied_tools=["other"])
    try:
        assert (await h.call("other")).is_error
        assert h.effects == []
    finally:
        h.close()


async def test_broken_policy_fails_closed(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text("{broken")
    h = Harness(tmp_path, policy=str(policy), journal=False)
    assert (await h.call("read")).is_error
    assert h.effects == []


async def test_policy_object_without_journal(tmp_path):
    h = Harness(
        tmp_path,
        policy=ApprovalPolicy.from_dict({"version": 1, "read_tools": ["read"]}),
        journal=False,
    )
    assert not (await h.call("read")).is_error
    assert (await h.call("write")).is_error  # default deny
    assert h.prompts == []


async def test_defaults_unchanged_without_options(tmp_path):
    h = Harness(tmp_path, journal=False)
    assert h.mw.freeze_arguments is False
    await h.call()
    await h.call()
    assert len(h.effects) == 2  # no journal, no replay
