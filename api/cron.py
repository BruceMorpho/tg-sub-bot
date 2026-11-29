import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler

from telegram import Bot

try:
    from _shared import (BOT_TOKEN, delete_user, expired_users, notify_admins,
                         remove_from_channel)
except ImportError:
    from api._shared import (BOT_TOKEN, delete_user, expired_users, notify_admins,
                             remove_from_channel)


async def run():
    removed, failed = [], []
    async with Bot(BOT_TOKEN) as bot:
        for uid, name in expired_users():
            label = f"{name or uid} ({uid})"
            try:
                await remove_from_channel(bot, uid)
                delete_user(uid)  # delete only after a successful kick
                removed.append(label)
            except Exception as e:
                print(f"failed to remove {uid}: {e}")
                failed.append(label)  # stays in DB, retried tomorrow
        if removed or failed:
            text = "Daily check done."
            if removed:
                text += "\n\nRemoved (expired):\n" + "\n".join(removed)
            if failed:
                text += "\n\nFailed (will retry tomorrow):\n" + "\n".join(failed)
            await notify_admins(bot, text)
    return {"removed": removed, "failed": failed}


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Vercel Cron sends: Authorization: Bearer <CRON_SECRET>
        secret = os.environ.get("CRON_SECRET", "")
        if not secret or self.headers.get("Authorization") != f"Bearer {secret}":
            self.send_response(401)
            self.end_headers()
            return
        result = asyncio.run(run())
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())
      
