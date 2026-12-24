import asyncio
import json
import hmac
import os
import time
from http.server import BaseHTTPRequestHandler

from telegram import Update

try:
    from _shared import build_app, report_failure
except ImportError:
    from api._shared import build_app, report_failure

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")


async def process(data: dict):
    started = time.monotonic()
    app = build_app()
    await app.initialize()
    initialized = time.monotonic()
    try:
        await app.process_update(Update.de_json(data, app.bot))
        errors = app.bot_data.get("processing_errors", [])
        if errors:
            raise errors[0]
    finally:
        processed = time.monotonic()
        await app.shutdown()
        if "callback_query" in data:
            print(f"callback timing: init_ms={round((initialized-started)*1000)} "
                  f"handler_ms={round((processed-initialized)*1000)} "
                  f"total_ms={round((time.monotonic()-started)*1000)}")


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if os.environ.get("VERCEL_ENV") == "preview":
            self.send_response(403)
            self.end_headers()
            return
        supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not WEBHOOK_SECRET or not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            self.send_response(403)
            self.end_headers()
            return
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, TypeError):
            self.send_response(400)
            self.end_headers()
            return
        try:
            asyncio.run(process(data))
        except Exception as e:
            asyncio.run(report_failure("Telegram webhook", e))
            self.send_response(503)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
