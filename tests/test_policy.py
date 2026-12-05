"""Tests for the JSON approval policy."""

from __future__ import annotations

import json
import os

import pytest

from mcp_extras.policy import ApprovalPolicy, PolicyError

APPROVER = "15550000001@c.us"
GROUP_OK = "120363000000000001@g.us"
GROUP_BAD = "120363000000000002@g.us"


def _policy(**changes) -> ApprovalPolicy:
    data = {
        "version": 1,
        "approver": APPROVER,
        "aliases": {"999000000001@lid": APPROVER},
        "read_tools": ["list_messages"],
        "standing_tools": ["send_status", "danger"],
        "denied_tools": ["danger"],
        "allowed_groups": [GROUP_OK],
        "default": "approve",
        **changes,
    }
    return ApprovalPolicy.from_dict(data)


def test_decision_order():
    p = _policy()
    assert p.decide("list_messages", {}) == "read"
    assert p.decide("send_status", {"chatId": APPROVER}) == "standing"
    assert p.decide("unknown_tool", {}) == "approve"


def test_denied_beats_standing():
    assert _policy().decide("danger", {}) == "deny"


def test_default_is_deny():
    p = ApprovalPolicy.from_dict({"version": 1, "standing_tools": ["send_status"]})
    assert p.decide("anything", {}) == "deny"
    assert p.decide("send_status", {}) == "standing"


def test_unlisted_group_denied_even_when_nested():
    p = _policy()
    assert p.decide("send_status", {"chatId": GROUP_OK}) == "standing"
    assert p.decide("send_status", {"chatId": GROUP_BAD}) == "deny"
    nested = {"reaction": {"messageId": f"false_{GROUP_BAD}_ABC"}}
    assert p.decide("unknown_tool", nested) == "deny"


def test_group_check_disabled_without_allow_list():
    p = ApprovalPolicy.from_dict({"version": 1, "default": "approve"})
    assert p.decide("send", {"chatId": GROUP_BAD}) == "approve"


def test_aliases_resolve():
    p = _policy()
    assert p.resolve_id("999000000001@lid") == APPROVER
    assert p.resolve_id("15550000003@c.us") == "15550000003@c.us"


@pytest.mark.parametrize(
    "bad",
    [
        {"version": 2},
        {"read_tools": "x"},
        {"denied_tools": [1]},
        {"aliases": {"a": 1}},
        {"default": "allow"},
        {"approver": 5},
        {"group_id_pattern": "("},
    ],
)
def test_malformed_policy_rejected(bad):
    with pytest.raises(PolicyError):
        ApprovalPolicy.from_dict({"version": 1, **bad})


def test_load_and_permission_checks(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "read_tools": ["r"]}))
    path.chmod(0o600)
    p = ApprovalPolicy.load(path, check_permissions=True)
    assert p.decide("r") == "read"
    assert p.fingerprint

    path.chmod(0o666)
    assert ApprovalPolicy.load(path).decide("r") == "read"  # checks are optional
    with pytest.raises(PolicyError, match="unsafe"):
        ApprovalPolicy.load(path, check_permissions=True)

    link = tmp_path / "link.json"
    os.symlink(path, link)
    with pytest.raises(PolicyError):
        ApprovalPolicy.load(link)
    with pytest.raises(PolicyError):
        ApprovalPolicy.load(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(PolicyError):
        ApprovalPolicy.load(tmp_path / "bad.json")
