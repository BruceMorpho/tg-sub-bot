import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler

from telegram import Update

try:
    from _shared import build_app
except ImportError:
    from api._shared import build_app

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")


async def process(data: dict):
    app = build_app()
    await app.initialize()
    try:
        await app.process_update(Update.de_json(data, app.bot))
    finally:
        await app.shutdown()


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
            self.send_response(403)
            self.end_headers()
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            asyncio.run(process(json.loads(body)))
        except Exception as e:
            print("webhook error:", e)
        self.send_response(200)  # always 200 so Telegram doesn't retry forever
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
      
