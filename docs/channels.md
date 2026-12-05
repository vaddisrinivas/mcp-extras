# Push approval channels: ntfy, Telegram, Slack

By default `approval-proxy` asks for approval with MCP elicitation, which shows a dialog in the
client. The engines below send the prompt to your phone or team chat instead. Each prompt
shows the server, tool, risk level and arguments (truncated). It also carries a random
128-bit nonce that works once. A press that has the wrong nonce, an old nonce, or comes from
the wrong user or chat is ignored.

Choose a channel with `--engine` or with `approvalProxy.engine` in the config file. Put secrets
in environment variables. They are never written to logs. Pass non-secret settings with
`--engine-option KEY=VALUE` or `approvalProxy.engineOptions`.

```jsonc
{
  "mcpServers": { "files": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"] } },
  "approvalProxy": {
    "engine": "telegram",
    "engineOptions": { "chatId": "-1001234567890", "allowedUserIds": ["111111111"], "timeout": 300 }
  }
}
```

When a request times out, the engine returns `None`, which the proxy treats as a denial.
Before it denies, the middleware retries an undecided result up to `--approval-retry-attempts`
times (2 by default), so a timeout sends the prompt again. To send only one prompt, pass
`--approval-retry-attempts 1`. If an engine has no `timeout` option, it uses `--timeout`
(default 120 s).

## ntfy

| option | env | notes |
|---|---|---|
| `topic` (required) | `NTFY_TOPIC` | topic your phone subscribes to |
| `serverUrl` | `NTFY_URL` | default `https://ntfy.sh`; self-hosted works |
| `replyTopic` | `NTFY_REPLY_TOPIC` | default `<topic>-reply` |
| `token` | `NTFY_TOKEN` | access token (`tk_...`), sent as Bearer |

```bash
export NTFY_TOPIC=approvals-7f3k9q2x        # long, unguessable name on public ntfy.sh
export NTFY_TOKEN=tk_xxxxxxxxxxxxxxxxxxxx   # optional, for protected topics
approval-proxy -u mcp.json --engine ntfy
```

Each notification has **Approve** and **Deny** buttons that run ntfy `http` actions. Tapping
one makes the phone post `approve:<nonce>` or `deny:<nonce>` to the reply topic. The engine
polls `GET /<replyTopic>/json?poll=1`.

ntfy messages do not say who sent them. Anyone who can read the prompt topic and publish to the
reply topic can approve. Use access-controlled topics, or long random names on ntfy.sh. If a
token is set, it is copied into the action buttons so the phone can publish. That means the
token is visible to anyone subscribed to the prompt topic.

```python
from mcp_extras import ApprovalMiddleware, NtfyEngine
mw = ApprovalMiddleware(engine=NtfyEngine(topic="approvals-7f3k9q2x", timeout=300))
```

## Telegram

| option | env | notes |
|---|---|---|
| `botToken` (required) | `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `chatId` (required) | `TELEGRAM_CHAT_ID` | only presses from this chat count |
| `allowedUserIds` | `TELEGRAM_ALLOWED_USER_IDS` | comma-separated; recommended for groups |

```bash
export TELEGRAM_BOT_TOKEN=123456:ABC-your-test-token
export TELEGRAM_CHAT_ID=-1001234567890
export TELEGRAM_ALLOWED_USER_IDS=111111111
approval-proxy -u mcp.json --engine telegram
```

The engine sends `sendMessage` with inline **Approve** and **Deny** buttons whose
`callback_data` is `a:<nonce>` or `d:<nonce>`. It long-polls `getUpdates` for
`callback_query` updates. For each press it calls `answerCallbackQuery`, then
`editMessageText` to show the result. Give this engine its own bot: `getUpdates` fails while
the bot has a webhook, and only one process can poll a bot at a time.

```python
from mcp_extras import TelegramEngine
engine = TelegramEngine(bot_token=os.environ["TELEGRAM_BOT_TOKEN"], chat_id=-1001234567890,
                        allowed_user_ids=[111111111])
```

## Slack

| option | env | notes |
|---|---|---|
| `webhookUrl` (required) | `SLACK_WEBHOOK_URL` | incoming webhook, posts the prompt |
| `appToken` | `SLACK_APP_TOKEN` | `xapp-...` (`connections:write`), turns on Socket Mode |
| `allowedUserIds` | `SLACK_ALLOWED_USER_IDS` | comma-separated `U...` ids; strongly recommended |

The prompt goes out through an incoming webhook as a Block Kit message with **Approve** and
**Deny** buttons. Slack sends button presses to your app's Interactivity setting. The engine
can receive them in two ways:

**1. Socket Mode (no public endpoint; works from the CLI).** In the Slack app, turn on Socket
Mode and Interactivity, then create an app-level token.

```bash
export SLACK_WEBHOOK_URL=https://hooks.slack.com/services/T000/B000/XXXX
export SLACK_APP_TOKEN=xapp-1-XXXX
export SLACK_ALLOWED_USER_IDS=U0123456789
approval-proxy -u mcp.json --engine slack
```

While a request is waiting, the engine keeps a websocket open, acknowledges every envelope, and
then uses the payload's `response_url` to replace the message with the result.

**2. HTTP interactivity (you host the Request URL).** Check the signature, then pass the
payload to the engine:

```python
from mcp_extras import SlackEngine, parse_interaction_body, verify_slack_signature

engine = SlackEngine(webhook_url=os.environ["SLACK_WEBHOOK_URL"], allowed_user_ids=["U0123456789"])

async def slack_interactivity(request):  # e.g. a Starlette route
    body = await request.body()
    if not verify_slack_signature(
        os.environ["SLACK_SIGNING_SECRET"],
        request.headers["X-Slack-Request-Timestamp"],
        body,
        request.headers["X-Slack-Signature"],
    ):
        return Response(status_code=401)
    await engine.handle_interaction(parse_interaction_body(body))
    return Response(status_code=200)
```

The CLI does not host this endpoint. With the CLI, use Socket Mode.
