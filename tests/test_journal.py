"""Tests for the durable effects journal and frozen arguments."""

from __future__ import annotations

import math
import os
import stat

import pytest
from fastmcp.tools import ToolResult

from mcp_extras.journal import (
    EffectJournal,
    EffectState,
    canonical_json,
    effect_key,
    freeze_args,
)


@pytest.fixture
def journal(tmp_path):
    j = EffectJournal(tmp_path / "effects.sqlite3")
    yield j
    j.close()


def test_effect_key_is_canonical_and_revisioned():
    a = effect_key("srv", "send", {"b": 1, "a": [1, {"y": 2, "x": 1}]})
    b = effect_key("srv", "send", {"a": [1, {"x": 1, "y": 2}], "b": 1})
    assert a == b
    assert a != effect_key("srv", "send", {"b": 1, "a": [1, {"x": 1, "y": 2}]}, "v2")
    assert a != effect_key("other", "send", {"b": 1, "a": [1, {"x": 1, "y": 2}]})


def test_freeze_args_is_deep_independent_copy():
    original = {"to": "15550000001@c.us", "nested": {"items": [1, 2]}}
    frozen = freeze_args(original)
    original["nested"]["items"].append(3)
    assert frozen == {"to": "15550000001@c.us", "nested": {"items": [1, 2]}}


@pytest.mark.parametrize("bad", [{"x": math.nan}, {"x": math.inf}, {"x": object()}, {"x": b"1"}])
def test_freeze_args_rejects_non_json(bad):
    with pytest.raises(ValueError):
        freeze_args(bad)


def test_canonical_json_sorted_compact():
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'


def test_lifecycle_and_replay(journal):
    entry, fresh = journal.begin("k")
    assert fresh and entry.state is EffectState.PENDING
    journal.start("k", "reply-1")
    journal.finish("k", ToolResult(content="sent", structured_content={"id": 7}))
    entry, fresh = journal.begin("k")
    assert not fresh and entry.state is EffectState.DONE
    stored = entry.tool_result()
    assert stored.content[0].text == "sent"
    assert stored.structured_content == {"id": 7}


def test_denied_key_can_be_retried(journal):
    journal.begin("k")
    journal.deny("k")
    assert journal.get("k").state is EffectState.DENIED
    _, fresh = journal.begin("k")
    assert fresh


def test_inflight_and_unknown_are_not_reclaimed(journal):
    journal.begin("k")
    assert journal.begin("k")[1] is False  # PENDING
    journal.start("k")
    assert journal.begin("k")[1] is False  # STARTED
    journal.mark_unknown("k")
    entry, fresh = journal.begin("k")
    assert not fresh and entry.state is EffectState.UNKNOWN


def test_reply_id_authorises_only_one_effect(journal):
    journal.begin("a")
    journal.begin("b")
    journal.start("a", "reply-1")
    with pytest.raises(RuntimeError, match="already used"):
        journal.start("b", "reply-1")
    assert journal.get("b").state is EffectState.PENDING


def test_restart_started_becomes_unknown_pending_becomes_denied(tmp_path):
    path = tmp_path / "effects.sqlite3"
    j = EffectJournal(path)
    j.begin("running")
    j.start("running")
    j.begin("waiting")
    j.close()
    with EffectJournal(path) as j2:
        assert j2.get("running").state is EffectState.UNKNOWN
        assert j2.get("waiting").state is EffectState.DENIED
        assert j2.begin("running")[1] is False  # never auto-retried


def test_resolve_unknown(journal):
    journal.begin("k")
    journal.start("k")
    journal.mark_unknown("k")
    journal.resolve("k", executed=False)
    assert journal.begin("k")[1] is True
    with pytest.raises(RuntimeError):
        journal.resolve("k", executed=True)


def test_replay_window_expires_done(tmp_path, monkeypatch):
    import mcp_extras.journal as mod

    with EffectJournal(tmp_path / "e.db", replay_window_seconds=60) as j:
        j.begin("k")
        j.start("k")
        j.finish("k", ToolResult(content="ok"))
        assert j.begin("k")[1] is False
        real = mod.time.time
        monkeypatch.setattr(mod.time, "time", lambda: real() + 61)
        assert j.begin("k")[1] is True


def test_single_owner_and_file_modes(tmp_path):
    path = tmp_path / "effects.sqlite3"
    with EffectJournal(path) as j:
        with pytest.raises(RuntimeError, match="another process"):
            EffectJournal(path)
        assert j.db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        for p in (path, f"{path}.lock"):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    EffectJournal(path).close()  # lock released on close
