"""Single Vercel entrypoint: routes /api/webhook and /api/cron."""
import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler

try:
    from api.webhook import WEBHOOK_SECRET, process
    from api.cron import run
except ImportError:  # running from inside api/
    from webhook import WEBHOOK_SECRET, process
    from cron import run


class handler(BaseHTTPRequestHandler):
    def _reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path != "/api/webhook":
            return self._reply(404)
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
            return self._reply(403)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            asyncio.run(process(json.loads(body)))
        except Exception as e:
            print("webhook error:", e)
        self._reply(200)  # always 200 so Telegram doesn't retry forever

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/api/cron":
            secret = os.environ.get("CRON_SECRET", "")
            if not secret or self.headers.get("Authorization") != f"Bearer {secret}":
                return self._reply(401)
            result = asyncio.run(run())
            return self._reply(200, json.dumps(result).encode(), "application/json")
        self._reply(200, b"ok")
      
