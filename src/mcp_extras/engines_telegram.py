"""Telegram approval engine — inline-keyboard Approve / Deny buttons.

Flow
----
1. ``sendMessage`` to ``chat_id`` with an inline keyboard whose
   ``callback_data`` is ``a:<nonce>`` / ``d:<nonce>``.
2. Long-poll ``getUpdates`` for ``callback_query`` updates.
3. Accept a press only if it comes from ``chat_id`` (and, when configured,
   one of ``allowed_user_ids``) and carries a pending nonce.  Everything else
   is answered with a short notice and ignored.
4. ``answerCallbackQuery`` + ``editMessageText`` to show the outcome.

Note: ``getUpdates`` cannot run while a webhook is set for the bot, and only
one consumer may long-poll a bot at a time — use a dedicated bot token.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from .engines import ApprovalContext, ApprovalEngine
from .engines_common import build_plain_message, describe_error, log, new_nonce

_NAME = "TelegramEngine"


class TelegramEngine(ApprovalEngine):
    """Approve tool calls from a Telegram chat via inline buttons.

    Parameters
    ----------
    bot_token:
        Bot API token from @BotFather.  Never logged.
    chat_id:
        Chat that receives prompts and whose button presses are accepted.
    allowed_user_ids:
        Optional user ids allowed to decide (useful in group chats).  When
        empty, any member of ``chat_id`` may decide.
    timeout:
        Seconds to wait for a decision.  Returns ``None`` on timeout.
    poll_timeout:
        Long-poll seconds per ``getUpdates`` call (default 25).
    api_base:
        Bot API base URL (default ``https://api.telegram.org``).
    """

    def __init__(
        self,
        bot_token: str,
        chat_id: str | int,
        allowed_user_ids: list[str | int] | None = None,
        timeout: float = 300.0,
        poll_timeout: int = 25,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        if not bot_token:
            raise ValueError("TelegramEngine requires bot_token")
        if chat_id in (None, ""):
            raise ValueError("TelegramEngine requires chat_id")
        self._bot_token = bot_token
        self.chat_id = str(chat_id)
        self.allowed_user_ids = {str(u) for u in (allowed_user_ids or [])}
        self.timeout = timeout
        self.poll_timeout = poll_timeout
        self.api_base = api_base.rstrip("/")
        self._offset: int | None = None
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._poll_lock = asyncio.Lock()
        self._nonce_factory = new_nonce

    def __repr__(self) -> str:  # never leak the token
        return f"TelegramEngine(chat_id={self.chat_id!r})"

    def _url(self, method: str) -> str:
        return f"{self.api_base}/bot{self._bot_token}/{method}"

    async def _call(self, client: Any, method: str, payload: dict, timeout: float = 15.0) -> Any:
        resp = await client.post(self._url(method), json=payload, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} returned ok=false")
        return data.get("result")

    async def request_approval(self, ctx: ApprovalContext) -> bool | None:
        import httpx

        nonce = self._nonce_factory()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending[nonce] = fut
        deadline = loop.time() + self.timeout
        text = build_plain_message(ctx, args_limit=500)

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                try:
                    sent = await self._call(
                        client,
                        "sendMessage",
                        {
                            "chat_id": self.chat_id,
                            "text": text,
                            "reply_markup": {
                                "inline_keyboard": [
                                    [
                                        {"text": "✅ Approve", "callback_data": f"a:{nonce}"},
                                        {"text": "❌ Deny", "callback_data": f"d:{nonce}"},
                                    ]
                                ]
                            },
                        },
                    )
                except Exception as exc:
                    log(_NAME, f"send failed for `{ctx.tool_name}`: {describe_error(exc)}")
                    return None
                message_id = (sent or {}).get("message_id")
                log(_NAME, f"approval request sent for `{ctx.tool_name}`")

                while not fut.done():
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    async with self._poll_lock:
                        if fut.done():
                            break
                        await self._poll_once(client, min(self.poll_timeout, math.ceil(remaining)))

                if not fut.done():
                    log(_NAME, f"timeout for `{ctx.tool_name}`")
                    await self._edit(client, message_id, f"{text}\n\n⏱ Timed out")
                    return None

                decision = fut.result()
                verdict = "✅ Approved" if decision else "❌ Denied"
                log(_NAME, f"{verdict.split()[1].lower()} `{ctx.tool_name}`")
                await self._edit(client, message_id, f"{text}\n\n{verdict}")
                return decision
        finally:
            self._pending.pop(nonce, None)  # nonce is single-use

    async def _edit(self, client: Any, message_id: Any, text: str) -> None:
        if message_id is None:
            return
        try:
            await self._call(
                client,
                "editMessageText",
                {"chat_id": self.chat_id, "message_id": message_id, "text": text},
            )
        except Exception as exc:
            log(_NAME, f"editMessageText failed: {describe_error(exc)}")

    async def _poll_once(self, client: Any, long_poll: int) -> None:
        payload: dict[str, Any] = {
            "timeout": max(long_poll, 0),
            "allowed_updates": ["callback_query"],
        }
        if self._offset is not None:
            payload["offset"] = self._offset
        try:
            updates = await self._call(client, "getUpdates", payload, timeout=long_poll + 10.0)
        except Exception as exc:
            log(_NAME, f"getUpdates error: {describe_error(exc)}")
            await asyncio.sleep(min(1.0, max(long_poll, 0)))
            return
        for update in updates or []:
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._offset = max(self._offset or 0, update_id + 1)
            query = update.get("callback_query")
            if query:
                await self._handle_callback(client, query)

    async def _handle_callback(self, client: Any, query: dict) -> None:
        notice = self.resolve_callback(query)
        try:
            await self._call(
                client,
                "answerCallbackQuery",
                {"callback_query_id": query.get("id"), "text": notice},
            )
        except Exception as exc:
            log(_NAME, f"answerCallbackQuery failed: {describe_error(exc)}")

    def resolve_callback(self, query: dict) -> str:
        """Apply a ``callback_query`` to pending requests; return the toast text."""
        chat = str(((query.get("message") or {}).get("chat") or {}).get("id", ""))
        user = str((query.get("from") or {}).get("id", ""))
        if chat != self.chat_id or (self.allowed_user_ids and user not in self.allowed_user_ids):
            log(_NAME, "ignored button press from unauthorized chat/user")
            return "Not authorized"
        verb, sep, nonce = str(query.get("data", "")).partition(":")
        fut = self._pending.get(nonce) if sep else None
        if fut is None or fut.done() or verb not in {"a", "d"}:
            return "This request has expired"
        fut.set_result(verb == "a")
        self._pending.pop(nonce, None)
        return "Approved" if verb == "a" else "Denied"
