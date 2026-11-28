"""gs_stdlib_server.py - zero-dependency server (Python stdlib only). Same API as gs_api.py.

    python gs_stdlib_server.py [port]        (default 8000)

Serves static/index.html and the JSON API, runs the alert loop, streams AI answers (SSE).
Use this if you cannot install FastAPI. For production-style serving prefer gs_api.py + uvicorn.
"""
from __future__ import annotations
import hmac, json, mimetypes, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import gs_ai, gs_alerts, gs_core

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LIMIT = gs_ai.RateLimiter(20, 60)
MAX_BODY = 20000

class H(BaseHTTPRequestHandler):
    server_version = "GRAMSURAKSHA/4.0"
    def log_message(self, *a): pass
    def _send(self, code, obj, ctype="application/json"):
        b = obj if isinstance(obj, bytes) else json.dumps(obj, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY: raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}")
    def _admin(self):
        want = os.environ.get("GS_ADMIN_TOKEN")
        if not want: self._send(503, {"detail": "GS_ADMIN_TOKEN is not set"}); return False
        if not hmac.compare_digest(self.headers.get("X-Admin-Token", ""), want): self._send(401, {"detail": "bad admin token"}); return False
        return True
    def do_GET(self):
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}; p = u.path
        try:
            if p == "/api/health": return self._send(200, {"service": "gramsuraksha", "version": "4.0", "time": gs_core.now_iso(), "alerts_mode": gs_alerts.make_sender().mode})
            if p == "/api/ai/status": return self._send(200, gs_ai.status())
            if p == "/api/weather/all":
                try: return self._send(200, gs_core.weather_all())
                except Exception: return self._send(502, {"detail": "weather service unavailable"})
            if p == "/api/weather":
                try: return self._send(200, gs_core.weather(q.get("city", "chennai")))
                except KeyError: return self._send(404, {"detail": "unknown city"})
                except Exception: return self._send(502, {"detail": "weather service unavailable"})
            if p.startswith("/api/"):
                con = gs_core.connect()
                try:
                    if p == "/api/latest": return self._send(200, {"reading": gs_core.latest(con, q.get("device"))})
                    if p == "/api/history": return self._send(200, {"readings": gs_core.history(con, q.get("device"), int(q.get("limit", 100)))})
                    if p == "/api/devices": return self._send(200, {"devices": gs_core.devices(con)})
                    if p == "/api/alerts":
                        rows = con.execute("SELECT ts,device_id,level,message,sent,detail FROM gs_alerts ORDER BY id DESC LIMIT ?", (max(1, min(int(q.get("limit", 10)), 100)),)).fetchall()
                        return self._send(200, {"alerts": [dict(r) for r in rows]})
                finally: con.close()
                return self._send(404, {"detail": "not found"})
            rel = "index.html" if p in ("", "/") else p.lstrip("/")
            f = os.path.normpath(os.path.join(STATIC, rel))
            if not f.startswith(STATIC) or not os.path.isfile(f): return self._send(404, {"detail": "not found"})
            self._send(200, open(f, "rb").read(), mimetypes.guess_type(f)[0] or "application/octet-stream")
        except Exception as e: self._send(500, {"detail": type(e).__name__})
    def do_POST(self):
        p = urlparse(self.path).path
        try: b = self._body()
        except Exception: return self._send(400, {"detail": "body must be JSON (max 20 kB)"})
        con = gs_core.connect()
        try:
            if p == "/api/ingest":
                if not gs_core.verify_device(con, self.headers.get("X-Device-Id", ""), self.headers.get("X-Device-Token", "")): return self._send(401, {"detail": "unknown device or bad token"})
                source = b.pop("source", "hardware") if isinstance(b, dict) else "hardware"
                if source not in gs_core.SOURCES: return self._send(422, {"detail": "bad source"})
                clean, errors, warnings = gs_core.validate(b)
                if errors: return self._send(422, {"detail": {"errors": errors}})
                rid, ts = gs_core.insert_reading(con, self.headers["X-Device-Id"], clean, source); return self._send(201, {"id": rid, "ts": ts, "warnings": warnings})
            if p == "/api/ai/chat": return self._chat(con, b)
            if p == "/api/ai/clear":
                if gs_ai.SESSION_RE.match(b.get("session", "")): gs_ai.history_clear(con, b["session"])
                return self._send(200, {"ok": True})
            if p == "/api/devices/register":
                if not self._admin(): return
                try: return self._send(201, {"id": b["id"], "token": gs_core.register_device(con, b.get("id", ""), b.get("name", ""), b.get("kind", "esp32"), b.get("city", ""))})
                except Exception as e: return self._send(400, {"detail": str(e)})
            if p == "/api/alerts/recipients":
                if not self._admin(): return
                try: gs_alerts.add_recipient(con, b.get("name", ""), b.get("channel", ""), b.get("phone", ""), bool(b.get("consent"))); return self._send(201, {"ok": True})
                except ValueError as e: return self._send(422, {"detail": str(e)})
            self._send(404, {"detail": "not found"})
        except Exception as e: self._send(500, {"detail": type(e).__name__})
        finally: con.close()
    def _chat(self, con, b):
        ip = self.client_address[0]
        if not LIMIT.allow(ip): return self._send(429, {"detail": "too many requests, slow down"})
        try:
            msg = gs_ai.clean_message(b.get("message")); session = b.get("session", "")
            if not gs_ai.SESSION_RE.match(session): raise ValueError("bad session id")
        except ValueError as e: return self._send(422, {"detail": str(e)})
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store"); self.send_header("X-Accel-Buffering", "no"); self.end_headers()
        def w(o): self.wfile.write(("data: " + json.dumps(o) + "\n\n").encode()); self.wfile.flush()
        try:
            for t in gs_ai.chat_stream(con, session, b.get("role", "analyst"), msg, b.get("city", "chennai") if b.get("city") in gs_core.CITIES else "chennai",
                                       b.get("client_context", ""), weather_fn=gs_core.weather_city): w({"t": t})
            w({"done": True})
        except (BrokenPipeError, ConnectionResetError): pass

def alert_loop(interval=30):
    sender = gs_alerts.make_sender()
    while True:
        try:
            con = gs_core.connect()
            try: gs_alerts.run_cycle(con, sender)
            finally: con.close()
        except Exception as e: print("alert cycle failed:", type(e).__name__)
        time.sleep(interval)

def serve(port=8000, host="0.0.0.0", alerts=True):
    gs_core.connect().close()
    if alerts: threading.Thread(target=alert_loop, args=(int(os.environ.get("GS_ALERT_INTERVAL", "30")),), daemon=True).start()
    srv = ThreadingHTTPServer((host, port), H); print("GRAMSURAKSHA on http://%s:%d  (AI: %s)" % (host, port, gs_ai.status())); srv.serve_forever()

if __name__ == "__main__":
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8000)
