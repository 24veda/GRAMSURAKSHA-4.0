"""gs_api.py - thin FastAPI layer over gs_core / gs_alerts.

Run:  uvicorn gs_api:app --host 0.0.0.0 --port 8000
Serves the website (static/index.html) and the JSON API from ONE origin, so the page needs no CORS.
Set GS_ADMIN_TOKEN (required for admin routes) and see .env.gs.example.
"""
from __future__ import annotations
import asyncio, hmac, os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import json
import gs_core, gs_alerts, gs_ai

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
INTERVAL = int(os.environ.get("GS_ALERT_INTERVAL", "30"))

def db():
    return gs_core.connect()

def admin(token):
    want = os.environ.get("GS_ADMIN_TOKEN")
    if not want: raise HTTPException(503, "GS_ADMIN_TOKEN is not set on the server")
    if not token or not hmac.compare_digest(token, want): raise HTTPException(401, "bad admin token")

async def alert_loop():
    sender = gs_alerts.make_sender()
    while True:
        try:
            con = db()
            try: await asyncio.get_running_loop().run_in_executor(None, gs_alerts.run_cycle, con, sender)
            finally: con.close()
        except Exception as e:  # keep the loop alive
            print("alert cycle failed:", type(e).__name__)
        await asyncio.sleep(INTERVAL)

@asynccontextmanager
async def lifespan(app):
    db().close()
    t = asyncio.create_task(alert_loop())
    yield
    t.cancel()

app = FastAPI(title="GRAMSURAKSHA API", version="4.0", lifespan=lifespan)

@app.get("/api/health")
def health():
    return {"service": "gramsuraksha", "version": "4.0", "time": gs_core.now_iso(),
            "alerts_mode": gs_alerts.make_sender().mode}

@app.post("/api/ingest", status_code=201)
async def ingest(request: Request, x_device_id: str = Header(""), x_device_token: str = Header("")):
    con = db()
    try:
        if not gs_core.verify_device(con, x_device_id, x_device_token): raise HTTPException(401, "unknown device or bad token")
        try: payload = await request.json()
        except Exception: raise HTTPException(400, "body must be JSON")
        source = payload.pop("source", "hardware") if isinstance(payload, dict) else "hardware"
        if source not in gs_core.SOURCES: raise HTTPException(422, "source must be hardware, manual or simulation")
        clean, errors, warnings = gs_core.validate(payload)
        if errors: raise HTTPException(422, {"errors": errors})
        rid, ts = gs_core.insert_reading(con, x_device_id, clean, source)
        return {"id": rid, "ts": ts, "warnings": warnings}
    finally: con.close()

@app.get("/api/latest")
def latest(device: str | None = None):
    con = db()
    try: return {"reading": gs_core.latest(con, device)}
    finally: con.close()

@app.get("/api/history")
def history(device: str | None = None, limit: int = 100):
    con = db()
    try: return {"readings": gs_core.history(con, device, limit)}
    finally: con.close()

@app.get("/api/devices")
def devices():
    con = db()
    try: return {"devices": gs_core.devices(con)}
    finally: con.close()

@app.get("/api/weather")
def weather(city: str = "chennai"):
    try: return gs_core.weather(city)
    except KeyError: raise HTTPException(404, "unknown city")
    except Exception: raise HTTPException(502, "weather service unavailable")

@app.get("/api/alerts")
def alerts(limit: int = 10):
    con = db()
    try:
        rows = con.execute("SELECT ts,device_id,level,message,sent,detail FROM gs_alerts ORDER BY id DESC LIMIT ?",
                           (max(1, min(limit, 100)),)).fetchall()
        return {"alerts": [dict(r) for r in rows]}
    finally: con.close()

@app.post("/api/devices/register", status_code=201)
async def register(request: Request, x_admin_token: str = Header("")):
    admin(x_admin_token); b = await request.json(); con = db()
    try:
        tok = gs_core.register_device(con, b.get("id", ""), b.get("name", ""), b.get("kind", "esp32"), b.get("city", ""))
        return {"id": b["id"], "token": tok, "note": "store this token now; it cannot be shown again"}
    except Exception as e: raise HTTPException(400, str(e))
    finally: con.close()

@app.post("/api/alerts/recipients", status_code=201)
async def add_recipient(request: Request, x_admin_token: str = Header("")):
    admin(x_admin_token); b = await request.json(); con = db()
    try:
        gs_alerts.add_recipient(con, b.get("name", ""), b.get("channel", ""), b.get("phone", ""), bool(b.get("consent")))
        return {"ok": True}
    except ValueError as e: raise HTTPException(422, str(e))
    finally: con.close()

@app.post("/api/alerts/test")
def test_alert(x_admin_token: str = Header("")):
    admin(x_admin_token); sender = gs_alerts.make_sender(); con = db()
    try:
        n = 0
        for r in con.execute("SELECT channel,phone FROM gs_recipients WHERE active=1"):
            n += bool(sender.send(r["channel"], r["phone"], gs_alerts.build_message("test", "warning", "this is a test message")).get("ok"))
        return {"mode": sender.mode, "delivered": n}
    finally: con.close()


LIMIT = gs_ai.RateLimiter(20, 60)

@app.get("/api/weather/all")
def weather_all():
    try: return gs_core.weather_all()
    except Exception: raise HTTPException(502, "weather service unavailable")

@app.get("/api/ai/status")
def ai_status():
    return gs_ai.status()

@app.post("/api/ai/chat")
async def ai_chat(request: Request):
    ip = request.client.host if request.client else "?"
    if not LIMIT.allow(ip): raise HTTPException(429, "too many requests, slow down")
    try: b = await request.json()
    except Exception: raise HTTPException(400, "body must be JSON")
    try:
        msg = gs_ai.clean_message(b.get("message")); session = b.get("session", "")
        if not gs_ai.SESSION_RE.match(session): raise ValueError("bad session id")
    except ValueError as e: raise HTTPException(422, str(e))
    city = b.get("city") if b.get("city") in gs_core.CITIES else "chennai"
    def gen():
        con = db()
        try:
            for t in gs_ai.chat_stream(con, session, b.get("role", "analyst"), msg, city, b.get("client_context", ""), weather_fn=gs_core.weather_city):
                yield "data: " + json.dumps({"t": t}) + "\n\n"
            yield "data: " + json.dumps({"done": True}) + "\n\n"
        finally: con.close()
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

@app.post("/api/ai/clear")
async def ai_clear(request: Request):
    b = await request.json(); con = db()
    try:
        if gs_ai.SESSION_RE.match(b.get("session", "")): gs_ai.history_clear(con, b["session"])
        return {"ok": True}
    finally: con.close()

@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))

if os.path.isdir(STATIC):
    app.mount("/", StaticFiles(directory=STATIC), name="static")
