# mcp-extras

**Human approval for any MCP server's dangerous tools: approve from your phone, run exactly once.**

[![CI](https://github.com/vaddisrinivas/mcp-extras/actions/workflows/test.yml/badge.svg)](https://github.com/vaddisrinivas/mcp-extras/actions/workflows/test.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![FastMCP 4 / MCP SDK 2](https://img.shields.io/badge/FastMCP%204%20%2F%20MCP%20SDK-2.x-purple.svg)](https://github.com/PrefectHQ/fastmcp)

`approval-proxy` sits between your MCP client and any MCP server. Reads pass straight through.
Writes and destructive calls wait for a human to approve them, in the client or on your phone.
The server itself needs no changes.

[![Demo: an agent's write call waits for approval on a phone, then runs once](docs/assets/demo.gif)](docs/assets/demo.mp4)

<sub>Click the GIF for the narrated version (`docs/assets/demo.mp4`).</sub>

## Why

- **Unattended agents.** Cron jobs, background agents and long runs call tools when nobody is
  watching. Someone still needs to say yes before `delete_*` or `send_*` runs.
- **Prompt injection.** A web page, email or file can tell the agent to call a tool. The
  approval prompt shows the exact tool and arguments before anything runs.
- **Client-side prompts don't reach background runs.** "Allow this tool?" dialogs only work when
  a person is sitting at that client. The proxy enforces approval at the server boundary and can
  ask on your phone instead.

## 30-second quickstart

No config file needed. Put `approval-proxy --` in front of the server command:

```bash
uvx --from git+https://github.com/vaddisrinivas/mcp-extras \
  approval-proxy -- npx -y @modelcontextprotocol/server-filesystem /tmp
```

Read tools (`read_file`, `list_directory`, ...) pass through. Write-like tools (`write_file`,
`move_file`, ...) ask first. The default channel is MCP elicitation, a dialog in your client.

### Add it to your client

Wrap the existing server command. Claude Desktop (`claude_desktop_config.json`), Cursor
(`mcp.json`) and Claude Code project config (`.mcp.json`) use the same shape:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/vaddisrinivas/mcp-extras",
        "approval-proxy", "--",
        "npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"
      ]
    }
  }
}
```

Claude Code CLI:

```bash
claude mcp add filesystem -- uvx --from git+https://github.com/vaddisrinivas/mcp-extras \
  approval-proxy -- npx -y @modelcontextprotocol/server-filesystem /tmp
```

Approval flags go before the `--`. Everything after it is the server command:

```bash
approval-proxy --mode all --engine ntfy -- npx -y @modelcontextprotocol/server-filesystem /tmp
```

You can still point at an existing config file: `approval-proxy --upstream mcp.json --server filesystem`.

### Install

Not on PyPI yet. Install from GitHub:

```bash
pip install "git+https://github.com/vaddisrinivas/mcp-extras"
# with the channel SDK's SSE extras
pip install "mcp-extras[channel] @ git+https://github.com/vaddisrinivas/mcp-extras"
```

Requires Python 3.11+ and FastMCP >= 4.2 (MCP Python SDK 2.x).

## Features

| Feature | How |
|---|---|
| Gate any stdio MCP server, no code changes | `approval-proxy -- <server cmd>` or `--upstream FILE` |
| Gating modes | `--mode destructive` (default), `all`, `annotated`, `none` |
| Allow / hard-deny lists (fnmatch globs) | `--allow "read_*"`, `--deny "delete_*"` |
| Approve from your phone or team chat | `--engine ntfy \| telegram \| slack` ([channels](docs/channels.md)) |
| Durable approvals: a write runs exactly once | `--journal FILE` ([details](docs/durable-approvals.md)) |
| Policy file: read / standing / denied tools, default deny | `--policy FILE` |
| Frozen arguments: what you approved is what runs | automatic with `--journal` or `--policy` |
| Audit log (JSON lines) | `--audit-log FILE` |
| Dry run: log decisions, never block | `--dry-run` |
| Approval cache for identical calls | `--approve-ttl SECONDS` |
| Two-step confirm for high-risk calls | `--high-risk-double-confirm` |
| Explain denials to the agent | `--explain` |
| Serve over SSE / streamable HTTP | `--transport sse --port 8765` |
| FastMCP middleware for your own server | `ApprovalMiddleware` |
| Per-tool overrides in code | `@approval_required` |
| Claude Code channel SDK | `ChannelServer` |

## Approval channels

| Channel | How you approve | Setup |
|---|---|---|
| MCP elicitation (default) | Dialog in the MCP client (if it supports elicitation) | none |
| ntfy | **Approve** / **Deny** buttons on the push notification | [docs/channels.md#ntfy](docs/channels.md#ntfy) |
| Telegram | Inline **Approve** / **Deny** buttons from your bot | [docs/channels.md#telegram](docs/channels.md#telegram) |
| Slack | Block Kit **Approve** / **Deny** buttons (Socket Mode or HTTP interactivity) | [docs/channels.md#slack](docs/channels.md#slack) |
| WhatsApp via WAHA (library) | Native Approve/Deny poll with strict binding, or a text reply | [docs/durable-approvals.md](docs/durable-approvals.md) |
| Webhook (library) | Your service answers an `elicitation/create`-shaped POST | [Engines reference](#engines-library) |
| Chained (library) | Try engines in order, e.g. client dialog, then phone | [Engines reference](#engines-library) |
| Custom callback (library) | Your own `async def (ctx) -> bool \| None` | [Engines reference](#engines-library) |

The CLI's `--engine` accepts `elicitation`, `ntfy`, `telegram` and `slack`. Secrets come from env
vars (`NTFY_TOKEN`, `TELEGRAM_BOT_TOKEN`, `SLACK_WEBHOOK_URL`, ...). Non-secret settings come
from `--engine-option KEY=VALUE`:

```bash
export TELEGRAM_BOT_TOKEN=123456:ABC-your-test-token
export TELEGRAM_CHAT_ID=-1001234567890
approval-proxy --engine telegram --engine-option timeout=300 -- my-mcp-server
```

The WAHA, webhook, chained and callback engines are used from Python (see below).

## Library usage

### FastMCP middleware

```python
from fastmcp import FastMCP
from mcp_extras import ApprovalMiddleware

mcp = FastMCP("my-server")

@mcp.tool()
def delete_record(id: str) -> str:
    ...

mcp.add_middleware(ApprovalMiddleware(mode="destructive", server_name="my-server"))
mcp.run()
```

### Decorator

```python
from mcp_extras import approval_required

@mcp.tool()
@approval_required(force=True, risk="high", reason="Permanently removes data")
def delete_record(id: str) -> str: ...

@mcp.tool()
@approval_required(always_allow=True)
def list_records() -> list[str]: ...

@mcp.tool()
@approval_required(annotations={"destructiveHint": True})
def overwrite_config(data: dict) -> None: ...
```

Call `await middleware.register_from_server(mcp)` after decorating to apply the metadata.

### Client dialog first, then phone

```python
from mcp_extras import ApprovalMiddleware, ChainedEngine, ElicitationEngine, NtfyEngine

engine = ChainedEngine([
    ElicitationEngine(timeout=30, fallthrough_on_timeout=True),
    NtfyEngine(topic="approvals-7f3k9q2x", timeout=300),
])
mcp.add_middleware(ApprovalMiddleware(mode="all", engine=engine))
```

### Claude Code channel SDK

Build [Claude Code channels](https://code.claude.com/docs/en/channels-reference): MCP servers
that push events into a Claude Code session (alerts, chat bridges, permission relay).

```python
from mcp_extras import ChannelServer

ch = ChannelServer("my-channel", instructions="Events arrive as <channel>...")
await ch.notify("build failed on main", meta={"severity": "high"})
await ch.run_stdio()
```

> Previously `mcp-approval-proxy`. Old import paths still work with a deprecation warning.

## Durable approvals (opt-in)

When an agent sends messages, moves money or touches production, "approved" should mean
"ran once, with exactly the arguments I saw":

- **Effects journal** (`--journal FILE`, SQLite): an approved write runs exactly once. A repeat
  of the same call returns the stored result without running or prompting again. A crash
  mid-call leaves the call `UNKNOWN`. It is never retried automatically; an operator resolves it.
- **Policy file** (`--policy FILE`, JSON): `read_tools`, `standing_tools`, `denied_tools`,
  `allowed_groups`. Anything else gets `default`, which is `deny` if omitted.
- **Frozen arguments**: arguments are deep-copied before approval, and only the approved copy is
  dispatched.
- **Strict WhatsApp binding** (WAHA): a vote counts only if it comes from the approver, on the
  exact poll, inside the time window. Replayed, stale, forwarded and group votes are rejected.

```bash
approval-proxy --upstream mcp.json --mode all \
  --journal ./effects.sqlite3 --policy ./policy.json --schema-revision 2026-12-01
```

Full guarantees and limits: [docs/durable-approvals.md](docs/durable-approvals.md).

## Reference

<details>
<summary><b>CLI flags</b></summary>

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `-- COMMAND...` | args | | Server command to wrap (alternative to `--upstream`) |
| `--upstream`, `-u` | `FILE` | | Upstream MCP server config JSON (Claude Desktop / `claude.json` format) |
| `--server`, `-s` | `NAME` | first server | Which server from the config to proxy |
| `--mode`, `-m` | `choice` | `destructive` | `destructive` / `all` / `annotated` / `none` |
| `--allow` | `PATTERN` | | Tool names or fnmatch globs that bypass approval (repeatable, comma-separated) |
| `--deny` | `PATTERN` | | Tool names or fnmatch globs that are always blocked (repeatable, comma-separated) |
| `--timeout` | `SECONDS` | from config | Seconds to wait for an elicitation response (0 to disable) |
| `--timeout-action` | `ACTION` | from config | `approve` or `deny` on timeout |
| `--approve-ttl` | `SECONDS` | `0` | Cache identical approved tool calls for N seconds |
| `--explain` | flag | `false` | Return policy/risk details in deny/block responses |
| `--high-risk-double-confirm` | flag | `false` | Require two approvals for high-risk actions |
| `--approval-retry-attempts` | `N` | from config | Retry undecided approvals up to N attempts |
| `--approval-retry-backoff` | `SECONDS` | from config | Initial retry backoff |
| `--approval-retry-max-backoff` | `SECONDS` | from config | Maximum retry backoff |
| `--approval-retry-multiplier` | `FLOAT` | from config | Retry backoff multiplier |
| `--approval-dedupe-key-fields` | `FIELDS` | from config | Fields hashed for the approval cache (`server,tool,args,risk`) |
| `--approval-dedupe-arg-keys` | `KEYS` | | Subset of argument keys used for dedupe |
| `--dry-run` | flag | `false` | Log decisions but never block |
| `--audit-log` | `FILE` | | Append every decision as a JSON line to FILE |
| `--journal` | `FILE` | | SQLite effects journal: completed calls are replayed, never re-executed |
| `--policy` | `FILE` | | JSON approval policy (read/standing/denied tools); replaces `--mode` decisions |
| `--schema-revision` | `REV` | | Revision string mixed into journal idempotency keys |
| `--engine` | `choice` | `elicitation` | `elicitation` / `ntfy` / `telegram` / `slack` |
| `--engine-option` | `KEY=VALUE` | | Non-secret engine option (repeatable); secrets go in env vars |
| `--transport` | `choice` | `stdio` | `stdio` / `sse` / `streamable-http` |
| `--host` | `HOST` | `127.0.0.1` | Bind host (sse/streamable-http only) |
| `--port` | `PORT` | `8765` | Bind port (sse/streamable-http only) |
| `--version` | flag | | Print version and exit |

More examples:

```bash
approval-proxy --upstream ./mcp.json --allow "read_*,list_*,get_*" --deny "delete_*,destroy_*" --explain
approval-proxy --upstream ./mcp.json --approve-ttl 30 --high-risk-double-confirm
approval-proxy --upstream ./mcp.json --dry-run --audit-log /tmp/approvals.jsonl
approval-proxy --upstream ./mcp.json --transport sse --host 0.0.0.0 --port 8765
approval-proxy --upstream ./mcp.json --timeout 30 --timeout-action deny
```

</details>

<details>
<summary><b>Approval modes and risk levels</b></summary>

| Mode | Behaviour |
|------|-----------|
| `destructive` (default) | Gate tools with `destructiveHint=true` or write-like name tokens |
| `all` | Gate every tool call regardless of annotations |
| `annotated` | Only gate tools explicitly annotated `destructiveHint=true` |
| `none` | Pass-through, no gating |

Write-like name tokens recognised by `destructive` mode: `write`, `create`, `update`,
`delete`, `remove`, `move`, `rename`, `execute`, `run`, `push`, `deploy`, `install`, and
~40 more. Snake_case, camelCase, kebab-case and PascalCase names are all split correctly.

| Risk | Condition |
|------|-----------|
| `high` | `destructiveHint=true` OR name contains `delete`, `destroy`, `remove`, `drop`, `wipe`, `kill`, `format`, ... |
| `medium` | Name contains a write-like token (full list in `middleware.py`) |
| `low` | All other tools when `mode="all"` |
| `unknown` | Pass-through tools in non-`all` modes |

</details>

<details>
<summary><b>Upstream config file format</b></summary>

Claude Desktop / `claude.json` format, with optional per-server `approvalRules` and a global
`approvalProxy` section:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
      "approvalRules": {
        "mode": "destructive",
        "alwaysAllow": ["read_file", "list_dir"],
        "alwaysDeny": ["delete_file"],
        "allowPatterns": ["get_*", "list_*", "read_*"],
        "denyPatterns": ["*delete*", "*destroy*", "*wipe*"],
        "customAnnotations": {
          "some_risky_tool": {"destructiveHint": true}
        },
        "timeout": 60,
        "timeoutAction": "deny",
        "approvalTtlSeconds": 30,
        "explainDecisions": true,
        "highRiskRequiresDoubleConfirmation": false,
        "approvalRetryAttempts": 2,
        "approvalRetryInitialBackoffSeconds": 0.5,
        "approvalRetryMaxBackoffSeconds": 5.0,
        "approvalRetryBackoffMultiplier": 2.0,
        "approvalOnTimeout": "deny",
        "approvalOnTransportError": "fallback",
        "approvalAllowInsecureHttp": false,
        "approvalAllowedHosts": [],
        "approvalDedupeKeyFields": ["server", "tool", "args"]
      }
    }
  },
  "approvalProxy": {
    "dryRun": false,
    "auditLog": "/tmp/mcp-approvals.jsonl",
    "defaultTimeout": 120,
    "defaultTimeoutAction": "deny",
    "approvalTtlSeconds": 0,
    "explainDecisions": false,
    "highRiskRequiresDoubleConfirmation": false,
    "engine": "elicitation",
    "engineOptions": {},
    "journalPath": "/var/lib/approvals/effects.sqlite3",
    "policyPath": "/etc/approvals/policy.json",
    "policyCheckPermissions": true,
    "schemaRevision": "2026-12-01"
  }
}
```

The single-server format (`{"command": "...", "args": [...]}`) and the array format
(`[{"name": "a", "command": "cmd_a"}, ...]`) also work.

</details>

<details>
<summary><b>Environment variable overrides</b></summary>

`ProxyConfig` uses [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
with the `APPROVAL_` prefix:

| Env var | Config field | Default |
|---------|-------------|---------|
| `APPROVAL_DRY_RUN` | `dry_run` | `false` |
| `APPROVAL_DEFAULT_TIMEOUT` | `default_timeout` | `120.0` |
| `APPROVAL_DEFAULT_TIMEOUT_ACTION` | `default_timeout_action` | `deny` |
| `APPROVAL_APPROVAL_TTL_SECONDS` | `approval_ttl_seconds` | `0.0` |
| `APPROVAL_EXPLAIN_DECISIONS` | `explain_decisions` | `false` |
| `APPROVAL_HIGH_RISK_REQUIRES_DOUBLE_CONFIRMATION` | `high_risk_requires_double_confirmation` | `false` |
| `APPROVAL_AUDIT_LOG` | `audit_log` | |

Config file values take precedence over env vars when loaded via `load_upstream_config()`.
Channel secrets (`NTFY_*`, `TELEGRAM_*`, `SLACK_*`) are listed in [docs/channels.md](docs/channels.md).

</details>

<details>
<summary><b>ApprovalMiddleware: full parameter reference</b></summary>

```python
ApprovalMiddleware(
    # -- Gating policy --
    mode="destructive",             # destructive | all | annotated | none
    always_allow=["read_file"],     # exact tool names: always pass-through
    always_deny=["rm_rf"],          # exact tool names: always block
    allow_patterns=["read_*"],      # fnmatch globs: pass-through
    deny_patterns=["*delete*"],     # fnmatch globs: block
    custom_annotations={            # override tool annotations by name
        "my_tool": {"destructiveHint": True},
    },

    # -- Approval engine --
    engine=ChainedEngine([...]),    # default: ElicitationEngine(timeout, timeout_action)
    timeout=120.0,                  # used only when engine= not supplied
    timeout_action="deny",          # used only when engine= not supplied

    # -- Idempotency / deduplication --
    approval_ttl_seconds=30.0,      # cache approvals for N seconds (0 = disabled)
    approval_dedupe_key_fields=["server","tool","args"],  # what to hash
    approval_dedupe_arg_keys=[],    # restrict arg hashing to these keys

    # -- Retry --
    approval_retry_attempts=1,
    approval_retry_initial_backoff_seconds=0.0,
    approval_retry_backoff_multiplier=2.0,
    approval_retry_max_backoff_seconds=5.0,

    # -- UX / observability --
    dry_run=False,                  # log decisions but never block
    explain_decisions=False,        # include reason in deny messages
    high_risk_requires_double_confirmation=False,
    server_name="upstream",         # label used in logs and approval messages
    audit=AuditLogger(...),         # custom audit logger

    # -- Durable approvals (opt-in) --
    journal=EffectJournal("effects.sqlite3"),
    policy="policy.json",           # path or ApprovalPolicy
    policy_check_permissions=False,
    schema_revision="",
    freeze_arguments=False,         # on automatically with journal or policy
)
```

</details>

<details id="engines-library">
<summary><b>Engines (library)</b></summary>

Every engine implements `request_approval(ctx) -> bool | None`: `True` approves, `False` denies,
and `None` means undecided. A `ChainedEngine` then tries the next engine; if all return `None`,
the call is denied.

**ElicitationEngine** (default) sends `elicitation/create` to the connected client. It returns
`None` when the client does not support elicitation.

```python
from mcp_extras import ElicitationEngine

engine = ElicitationEngine(timeout=120, timeout_action="deny", fallthrough_on_timeout=False)
```

**WebhookEngine** POSTs an MCP `ElicitRequestFormParams` body and expects an `ElicitResult` back:

```python
from mcp_extras import WebhookEngine

engine = WebhookEngine(
    url="https://approval-service.example.com/elicit",
    timeout=120.0,
    headers={"Authorization": "Bearer <token>"},
)
```

```json
{"mode": "form", "message": "Approval required — HIGH RISK\n...",
 "requestedSchema": {"type": "object",
   "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string"}},
   "required": ["approved"]}}
```

Expected response: `{"action": "accept|decline|cancel", "content": {"approved": true, "reason": "..."}}`.

**WAHAEngine** (WhatsApp via [WAHA](https://waha.devlike.pro/)). With `strict_binding=True` it
sends the full request, then a native Approve/Deny poll. The binding rules and the webhook HMAC
check are in [docs/durable-approvals.md](docs/durable-approvals.md). Without strict binding it
sends a text message and polls for a keyword reply (`yes`/`ok`/`approve`/`y`,
`no`/`deny`/`denied`/`cancel`/`n`).

```python
from mcp_extras import WAHAEngine

engine = WAHAEngine(
    waha_url="http://waha:3000",
    chat_id="15550000001@c.us",
    session="default",
    api_key="",
    strict_binding=True,
    timeout=300.0,
    poll_interval=2.0,
)
```

**WhatsAppEngine** talks to an HTTP approvals bridge with this contract:

```
POST /approvals  { "message": "...", "timeoutMs": 120000 }  ->  { "id": "abc123" }
GET  /approvals/{id}  ->  { "status": "pending" | "approved" | "denied" }
```

```python
from mcp_extras import TransportPolicy, WhatsAppEngine

engine = WhatsAppEngine(
    bridge_url="http://bridge:3002",
    api_mode="approvals",            # "approvals" | "whatsapp_poll" | "auto"
    poll_interval=1.0,
    timeout=120.0,
    transport_policy=TransportPolicy(allow_insecure_http=True),
)
```

**CallbackEngine** wraps your own async function:

```python
from mcp_extras import CallbackEngine, ChainedEngine, ElicitationEngine

async def auto_approve_low(ctx):
    return True if ctx.risk == "low" else None   # None: fall through

engine = ChainedEngine([CallbackEngine(auto_approve_low), ElicitationEngine()])
```

You can also subclass `ApprovalEngine` (the full `ApprovalContext` has `tool_name`, `args`,
`risk`, `reason`, `annotations`, ...), or implement
`ApprovalTransport.request(*, question, timeout, tool_name)` for a new HTTP backend.

</details>

<details>
<summary><b>TransportPolicy: HTTP hardening</b></summary>

`WhatsAppEngine` and `NanoclawApprovalsTransport` accept a `TransportPolicy`:

```python
from mcp_extras import TransportPolicy

policy = TransportPolicy(
    retry_attempts=2,
    retry_initial_backoff_seconds=0.5,
    retry_max_backoff_seconds=5.0,
    retry_backoff_multiplier=2.0,
    retryable_status_codes=frozenset({429, 500, 502, 503, 504}),
    on_timeout="deny",              # "deny" | "fallback"
    on_transport_error="fallback",  # "deny" | "fallback"
    allow_insecure_http=False,      # must be True for non-localhost http:// services
    allowed_hosts=frozenset(),      # restrict to specific hosts (empty = allow all)
    auth_token=None,                # Bearer token for the bridge endpoint
)
```

`allow_insecure_http=True` is required when `bridge_url` uses `http://` and the host is not
`localhost`, `127.0.0.1`, `::1` or `host.docker.internal`, for example an internal Docker service.

</details>

<details>
<summary><b>Audit log</b></summary>

Every gated call is logged to stderr (or a file) as newline-delimited JSON:

```json
{"ts": "2025-01-15T10:23:45.123Z", "server": "my-server", "tool": "shell",
 "decision": "approved", "risk": "high", "reason": "approved via ChainedEngine",
 "mode": "all", "duration_ms": 60683.1, "args": {"cmd": "ls -la"}}
```

```python
from mcp_extras import AuditLogger

audit = AuditLogger("/var/log/approvals.jsonl")
```

</details>

See [ARCHITECTURE.md](ARCHITECTURE.md) for the request lifecycle and module map.

## How it compares

| Approach | Where it runs | Blocks a call until a human approves? | Notes |
|---|---|---|---|
| Client permission prompts (Claude, Cursor, ...) | In the client UI | Yes, when someone is at that client | Per client; doesn't reach headless or scheduled runs |
| MCP gateways (e.g. ToolHive, agentgateway, Docker MCP Gateway) | Between clients and servers | Not their main focus | Isolation, auth, routing and policy; much broader scope than this project |
| Generic human-in-the-loop tools and frameworks | Inside your agent code | Yes | You wire approval into each agent or tool yourself |
| **mcp-extras** | Wraps one MCP server | Yes, in the client or on a phone | Small and single-purpose; can sit behind a gateway or alongside client prompts |

These approaches combine well. Features change quickly, so check each project's current docs.

## Security notes and limitations

- **Not a sandbox.** This is an approval layer. Anything with direct access to the upstream
  server or its credentials can bypass it.
- **Name heuristics can miss tools.** `destructive` mode relies on annotations and name tokens.
  For untrusted servers use `--mode all` or a `--policy` file (default deny).
- **Elicitation support varies by client.** Test your client, or use a phone channel or a
  `ChainedEngine` fallback.
- **Channel trust.** ntfy messages carry no sender identity, so anyone who can publish to the
  reply topic can approve. Use protected topics or long random names, and restrict Telegram and
  Slack to allowed user ids. See [docs/channels.md](docs/channels.md).
- **Exactly-once has limits.** Idempotency is keyed on the exact call. Remote content referenced
  by URL can still change after approval. The journal is POSIX-only and single-process.
- **Approval fatigue.** With `--mode all` people start rubber-stamping. Allow-list reads to cut noise.
- **Fails closed.** Timeouts and undecided channels deny by default. If the proxy is down, the
  tools are unavailable, so run it under a process manager for long-lived setups.
- **Alpha.** APIs may change before 1.0.

## Contributing

```bash
git clone https://github.com/vaddisrinivas/mcp-extras
cd mcp-extras
uv sync
uv run pytest
uv run ruff check . && uv run ruff format .
```

Issues and PRs are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Please don't post exploit
details in public issues.

## Related

- [Model Context Protocol](https://modelcontextprotocol.io/) and [FastMCP](https://github.com/PrefectHQ/fastmcp), which this builds on
- [olivetin-mcp](https://github.com/vaddisrinivas/olivetin-mcp): MCP server for OliveTin that uses these approval patterns

## License

MIT. See [LICENSE](LICENSE).

---

If this saves you from one bad tool call, a star helps other people find it.
