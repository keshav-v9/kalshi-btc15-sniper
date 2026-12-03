"""Discord / Telegram alerts. Configured only through environment variables:
DISCORD_BOT_TOKEN + DISCORD_USER_ID (a direct message from your own bot),
DISCORD_WEBHOOK_URL (a channel post), or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID.
With none set, alerts go to the log only. Sends are fire-and-forget and never raise.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx

log = logging.getLogger("alerts")


class Alerter:
    def __init__(self, env: dict[str, str] | None = None, prefix: str = "",
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        env = dict(os.environ) if env is None else env
        self.discord = env.get("DISCORD_WEBHOOK_URL")
        self.dm_token = env.get("DISCORD_BOT_TOKEN")
        self.dm_user = env.get("DISCORD_USER_ID")
        self._dm_channel: str | None = None
        self._transport = transport
        self.tg_token = env.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = env.get("TELEGRAM_CHAT_ID")
        self.prefix = prefix
        self._tasks: set[asyncio.Task] = set()

    @property
    def configured(self) -> bool:
        return bool(self.discord or (self.dm_token and self.dm_user) or (self.tg_token and self.tg_chat))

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
            async with httpx.AsyncClient(timeout=5, transport=self._transport) as c:
                if self.dm_token and self.dm_user:
                    await self._dm(c, msg)
                if self.discord:
                    await c.post(self.discord, json={"content": msg[:1900]})
                if self.tg_token and self.tg_chat:
                    await c.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                                 json={"chat_id": self.tg_chat, "text": msg[:4000]})
        except Exception as e:  # noqa: BLE001 - alerts must never take the bot down
            log.error("alert delivery failed: %s", type(e).__name__)

    async def _dm(self, c: httpx.AsyncClient, msg: str) -> None:
        """Discord DM via the REST API (no gateway): open the DM channel once, then post."""
        api = "https://discord.com/api/v10"
        auth = {"Authorization": f"Bot {self.dm_token}"}
        if self._dm_channel is None:
            r = await c.post(f"{api}/users/@me/channels", headers=auth, json={"recipient_id": self.dm_user})
            if r.status_code >= 400:
                log.error("discord DM setup failed: HTTP %s", r.status_code)  # never log the token
                return
            self._dm_channel = r.json()["id"]
        r = await c.post(f"{api}/channels/{self._dm_channel}/messages", headers=auth, json={"content": msg[:1900]})
        if r.status_code >= 400:
            log.error("discord DM failed: HTTP %s", r.status_code)


def settlement_message(row: dict, total_pnl: float, trades: int) -> str:
    """One line per settled trade, e.g. for a phone notification."""
    pnl = float(row["pnl_usd"])
    won = row.get("result") == row.get("outcome")
    head = f"✅ WON +${pnl:.2f}" if won else f"❌ LOST -${abs(pnl):.2f}"
    side = str(row.get("outcome") or "").upper()
    price = row.get("avg_price_pp", 0) / 100
    return (f"{head} on {row.get('ticker')} ({row.get('filled_cc', 0) / 100:g} {side} @ {price:.1f}c). "
            f"Total {'+' if total_pnl >= 0 else '-'}${abs(total_pnl):.2f} over {trades} "
            f"trade{'s' if trades != 1 else ''}.")
