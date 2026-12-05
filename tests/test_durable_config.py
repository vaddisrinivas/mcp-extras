"""Config / CLI / proxy wiring for the opt-in durable approval options."""

from __future__ import annotations

import json
from unittest.mock import patch

from click.testing import CliRunner

from mcp_extras.__main__ import main
from mcp_extras.config import ProxyConfig, ServerConfig, load_upstream_config
from mcp_extras.journal import EffectJournal
from mcp_extras.proxy import build_proxy


def test_config_defaults_off():
    cfg = ProxyConfig()
    assert cfg.journal_path is None and cfg.policy_path is None
    assert cfg.schema_revision == "" and cfg.policy_check_permissions is False


def test_config_parses_approval_proxy_section(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "command": "echo",
                "approvalProxy": {
                    "journalPath": "/tmp/x/effects.sqlite3",
                    "policyPath": "/tmp/x/policy.json",
                    "policyCheckPermissions": True,
                    "schemaRevision": "v3",
                },
            }
        )
    )
    _, cfg = load_upstream_config(path)
    assert cfg.journal_path == "/tmp/x/effects.sqlite3"
    assert cfg.policy_path == "/tmp/x/policy.json"
    assert cfg.policy_check_permissions is True
    assert cfg.schema_revision == "v3"


def test_cli_help_lists_new_flags():
    result = CliRunner().invoke(main, ["--help"])
    assert result.exit_code == 0
    for flag in ("--journal", "--policy", "--schema-revision"):
        assert flag in result.output


async def test_build_proxy_wires_journal_and_policy(tmp_path):
    proxy_cfg = ProxyConfig(
        journal_path=str(tmp_path / "effects.sqlite3"),
        policy_path=str(tmp_path / "policy.json"),
        schema_revision="v1",
    )
    with patch("mcp_extras.proxy.Client"), patch("mcp_extras.proxy.create_proxy") as create:
        await build_proxy(
            server_cfg=ServerConfig(name="srv", command="echo"),
            proxy_cfg=proxy_cfg,
            mode="all",
            always_allow=[],
            always_deny=[],
        )
    mw = create.return_value.add_middleware.call_args[0][0]
    try:
        assert isinstance(mw.journal, EffectJournal)
        assert mw.policy == str(tmp_path / "policy.json")
        assert mw.schema_revision == "v1" and mw.freeze_arguments
    finally:
        mw.journal.close()
