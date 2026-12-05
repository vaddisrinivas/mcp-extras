# Durable approvals (opt-in)

Three small pieces you can enable independently. With none of them configured,
`ApprovalMiddleware` behaves exactly as before.

| Piece | Enable with | Module |
|---|---|---|
| Effects journal (idempotency) | `--journal PATH` / `journalPath` / `journal=EffectJournal(...)` | `mcp_extras.journal` |
| Policy file | `--policy PATH` / `policyPath` / `policy=...` | `mcp_extras.policy` |
| Strict WhatsApp binding | `WAHAEngine(strict_binding=True)` | `mcp_extras.waha_binding` |

Frozen arguments switch on automatically with a journal or a policy, or on
their own with `freeze_arguments=True`.

## Configuration

```json
{
  "mcpServers": { "messaging": { "command": "my-mcp-server" } },
  "approvalProxy": {
    "journalPath": "/var/lib/approvals/effects.sqlite3",
    "policyPath": "/etc/approvals/policy.json",
    "policyCheckPermissions": true,
    "schemaRevision": "2026-12-01"
  }
}
```

```bash
approval-proxy --upstream mcp.json --mode all \
  --journal /var/lib/approvals/effects.sqlite3 \
  --policy /etc/approvals/policy.json --schema-revision 2026-12-01
```

Policy file (all ids synthetic):

```json
{
  "version": 1,
  "approver": "15550000001@c.us",
  "aliases": {"999000000001@lid": "15550000001@c.us"},
  "read_tools": ["list_messages"],
  "standing_tools": ["send_status_update"],
  "denied_tools": ["delete_chat"],
  "allowed_groups": ["120363000000000001@g.us"],
  "default": "approve"
}
```

Decision order: `denied_tools` → deny; `read_tools` → run without approval or
journal; group ids in the arguments not in `allowed_groups` → deny (check is
on only when `allowed_groups` is present); `standing_tools` → run
without a prompt, but journaled; anything else → `default` (`"deny"` if
omitted, or `"approve"` to ask the engine). `always_deny` / `deny_patterns`
still block first. The file is re-read on every call. With
`policyCheckPermissions`, it must be a regular file owned by root or the
current user and not group/other-writable.

Library use with strict WhatsApp binding:

```python
import json

from mcp_extras import ApprovalMiddleware, ApprovalPolicy, EffectJournal, WAHAEngine
from mcp_extras.waha_binding import verify_webhook_hmac

policy = ApprovalPolicy.load("/etc/approvals/policy.json", check_permissions=True)
engine = WAHAEngine(
    waha_url="http://waha:3000",
    chat_id=policy.approver,
    aliases=policy.aliases,
    strict_binding=True,
    timeout=120,
)
mw = ApprovalMiddleware(
    mode="all",
    engine=engine,
    journal=EffectJournal("/var/lib/approvals/effects.sqlite3"),
    policy="/etc/approvals/policy.json",
    schema_revision="2026-12-01",
)

# In your WAHA webhook receiver (raw body, before JSON parsing):
def on_webhook(raw_body: bytes, headers: dict) -> None:
    if verify_webhook_hmac(raw_body, headers.get("X-Webhook-Hmac"), WEBHOOK_SECRET):
        engine.handle_event(json.loads(raw_body))
```

Without a webhook, the engine falls back to polling recent chat history
every `poll_interval` seconds. The same binding rules apply.

## Guarantees

**Journal** (SQLite, `DELETE` journal mode, `synchronous=FULL`):

- Idempotency key = SHA-256 of server + tool + canonical JSON arguments +
  schema revision.
- States: `PENDING → STARTED → DONE`, `PENDING → DENIED`, `STARTED → UNKNOWN`.
- A repeat of a `DONE` call returns the stored result and does not
  re-execute or prompt again. Set `EffectJournal(..., replay_window_seconds=N)`
  to limit how long results are replayed.
- An exception, a cancellation, an `is_error` result or a failed write to
  the journal leaves the call `UNKNOWN`. `UNKNOWN` calls are never retried
  automatically: identical calls are refused until an operator calls
  `journal.resolve(key, executed=...)`.
- On startup, `STARTED` becomes `UNKNOWN` and `PENDING` becomes `DENIED`.
- A `DENIED` call may be asked again as a fresh request.
- An approval reply id can authorise only one effect (`UNIQUE` column).
- One process owns the journal (`flock` on `<path>.lock`, non-blocking). The
  database and lock file are mode `0600`. POSIX only.

**Frozen arguments**: arguments are deep-copied as strict JSON (no NaN or
Infinity, no non-JSON types) before approval. The approver sees a separate
copy. If that copy changes, the call is denied. Only the frozen copy is
dispatched. The policy is re-checked just before dispatch.

**Strict binding** (`WAHAEngine(strict_binding=True)`): the engine sends the
complete request, followed by a native Approve/Deny poll that quotes it. If
the poll cannot be sent, text replies still work. A decision counts only if
all of these hold:

- it is in the configured WAHA session;
- it comes from the approver (after alias mapping), not `fromMe` and not a
  group participant;
- its timestamp falls between the prompt being sent and the prompt expiring;
- it carries a reply id that has not been used before;
- a poll vote has exactly one option and references the exact poll id, and
  the poll is bot-authored;
- a text reply is exactly `approve`, `approved`, `deny` or `denied`, is not
  forwarded, and quotes the prompt or poll if it quotes anything.

Requests over 12,000 bytes are refused rather than truncated. `handle_event`
trusts its input, so always verify the webhook HMAC first.

## Not covered

- There is no general exactly-once guarantee across different arguments.
  Idempotency is keyed on the exact call content.
- Remote content referenced by URL in the arguments can still change after
  approval.
- A cached approval (`approval_ttl_seconds`) still skips the prompt, but with
  a journal enabled the call is journaled.
