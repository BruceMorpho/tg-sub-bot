import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler

from telegram import Bot

try:
    from _shared import (
        BOT_TOKEN,
        expired_users,
        notify_admins,
        remove_if_expired,
        expiring_soon,
        send_expiry_alerts,
        send_pending_reminder,
        send_member_renewal_notices,
        backup_daily,
        report_failure,
    )
except ImportError:
    from api._shared import (
        BOT_TOKEN,
        expired_users,
        notify_admins,
        remove_if_expired,
        expiring_soon,
        send_expiry_alerts,
        send_pending_reminder,
        send_member_renewal_notices,
        backup_daily,
        report_failure,
    )

REMIND_DAYS = int(os.environ.get("REMIND_DAYS", "3"))


async def run():
    # First preserve a recovery snapshot. A failed backup must not start removals.
    backup_daily()
    removed, failed = [], []
    pending = 0
    async with Bot(BOT_TOKEN) as bot:
        for uid, name in expired_users():
            label = f"{name or uid} ({uid})"
            try:
                if await remove_if_expired(bot, uid):
                    removed.append(label)
            except Exception as e:
                print(f"expired removal failed: {type(e).__name__}")
                failed.append(label)
        if removed or failed:
            # Chunk messages to stay below Telegram's 4096-character limit.
            lines = ["Daily check done."]
            if removed:
                lines += ["Removed (expired):"] + removed
            if failed:
                lines += ["Failed (will retry tomorrow):"] + failed
            chunk = ""
            for line in lines:
                if len(chunk) + len(line) + 1 > 3500:
                    await notify_admins(bot, chunk)
                    chunk = ""
                chunk += line[:1000] + "\n"
            if chunk:
                await notify_admins(bot, chunk)
        try:
            soon = expiring_soon(max(1, min(30, REMIND_DAYS)))
            if soon:
                await send_expiry_alerts(bot, soon)
        except Exception as e:
            await report_failure("Expiry reminders", e)
        try:
            pending = await send_pending_reminder(bot)
        except Exception as e:
            await report_failure("Pending approval reminder", e)
        # User reminders are independent, optional, once per expiry, and never
        # interfere with expiry removal or existing manual admin notices.
        try:
            await send_member_renewal_notices(bot)
        except Exception as e:
            await report_failure("Member renewal notices", e)
    return {"removed": len(removed), "failed": len(failed), "pending": pending}


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Vercel Cron sends: Authorization: Bearer <CRON_SECRET>
        secret = os.environ.get("CRON_SECRET", "")
        if not secret or self.headers.get("Authorization") != f"Bearer {secret}":
            self.send_response(401)
            self.end_headers()
            return
        if os.environ.get("VERCEL_ENV") == "preview":
            self.send_response(403)
            self.end_headers()
            return
        try:
            result = asyncio.run(run())
        except Exception as e:
            asyncio.run(report_failure("Daily subscription check", e))
            self.send_response(503)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())
