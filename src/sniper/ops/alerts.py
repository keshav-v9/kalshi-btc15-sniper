"""Discord / Telegram alerts. Configured only through environment variables:
DISCORD_WEBHOOK_URL, or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID. With none set,
alerts go to the log only. Sends are fire-and-forget and never raise.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

log = logging.getLogger("alerts")


class Alerter:
    def __init__(self, env: dict[str, str] | None = None, prefix: str = "") -> None:
        env = dict(os.environ) if env is None else env
        self.discord = env.get("DISCORD_WEBHOOK_URL")
        self.tg_token = env.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = env.get("TELEGRAM_CHAT_ID")
        self.prefix = prefix
        self._tasks: set[asyncio.Task] = set()

    @property
    def configured(self) -> bool:
        return bool(self.discord or (self.tg_token and self.tg_chat))

    def send(self, text: str) -> None:
        msg = f"{self.prefix}{text}"
        log.warning("ALERT %s", msg)
        if not self.configured:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self._post(msg))
            return
        t = loop.create_task(self._post(msg))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _post(self, msg: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                if self.discord:
                    await c.post(self.discord, json={"content": msg[:1900]})
                if self.tg_token and self.tg_chat:
                    await c.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                                 json={"chat_id": self.tg_chat, "text": msg[:4000]})
        except Exception as e:  # noqa: BLE001 - alerts must never take the bot down
            log.error("alert delivery failed: %s", type(e).__name__)
