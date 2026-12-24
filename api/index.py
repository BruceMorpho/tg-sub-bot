"""Single Vercel entrypoint: routes /api/webhook, /api/cron and /api/setup."""

import asyncio
import json
import hmac
import os
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

try:
    from api.webhook import WEBHOOK_SECRET, process
    from api.cron import run
    from api._shared import report_failure
except ImportError:  # running from inside api/
    from webhook import WEBHOOK_SECRET, process
    from cron import run
    from _shared import report_failure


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
        if os.environ.get("VERCEL_ENV") == "preview":
            return self._reply(403, b"Production webhook only")
        supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not WEBHOOK_SECRET or not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            return self._reply(403)
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError()
        except (ValueError, TypeError):
            return self._reply(400)
        try:
            asyncio.run(process(data))
        except Exception as e:
            asyncio.run(report_failure("Telegram webhook", e))
            # Let Telegram retry transient failures; plan actions are idempotent.
            return self._reply(503)
        self._reply(200)

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/")
        if path == "/api/cron":
            secret = os.environ.get("CRON_SECRET", "")
            if not secret or self.headers.get("Authorization") != f"Bearer {secret}":
                return self._reply(401)
            if os.environ.get("VERCEL_ENV") == "preview":
                return self._reply(403, b"Production cron only")
            try:
                result = asyncio.run(run())
            except Exception as e:
                asyncio.run(report_failure("Daily subscription check", e))
                return self._reply(503, b"Daily check failed")
            return self._reply(200, json.dumps(result).encode(), "application/json")
        # The first bot already has its own production webhook. Never reset it here.
        if path == "/api/setup":
            return self._reply(404)
        self._reply(200, b"ok")
