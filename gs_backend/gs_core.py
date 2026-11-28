"""gs_core.py - dependency-free backend logic for GRAMSURAKSHA (stdlib only).

Separate SQLite file (default data/gramsuraksha.db): your original DISASTERMATRIX
database is never written to. `legacy_import` can COPY rows out of it read-only.
"""
from __future__ import annotations
import hashlib, hmac, json, math, os, secrets, sqlite3, time, urllib.parse, urllib.request
from datetime import datetime, timezone

DB_PATH = os.environ.get("GS_DB", "data/gramsuraksha.db")
CITIES = {  # rounded city-centre coordinates
    "chennai": (13.0827, 80.2707), "trichy": (10.7905, 78.7047),
    "pondy": (11.9416, 79.8083), "thiruvarur": (10.773, 79.637)}
SOURCES = ("hardware", "manual", "simulation")
try:  # keep one rule set with arduino_lab.py when it sits beside this file
    from arduino_lab import FIELD_RULES
except Exception:  # pragma: no cover
    FIELD_RULES = {"water_level_cm": (0, 400, True), "distance_cm": (2, 400, True),
                   "soil_moisture_pct": (0, 100, True), "water_sensor": (0, 1, True),
                   "pump_status": (0, 1, True), "buzzer_status": (0, 1, True),
                   "temperature_c": (0, 50, False), "humidity_pct": (20, 90, False),
                   "mq7_raw": (0, 65535, True)}
COLS = ["water_level_cm", "distance_cm", "soil_moisture_pct", "water_sensor",
        "temperature_c", "humidity_pct", "mq7_raw"]

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

SCHEMA = """
CREATE TABLE IF NOT EXISTS gs_devices(id TEXT PRIMARY KEY, name TEXT, kind TEXT, city TEXT,
  token_hash TEXT NOT NULL, created_at TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS gs_readings(id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
  ts TEXT NOT NULL, source TEXT NOT NULL, water_level_cm REAL, distance_cm REAL, soil_moisture_pct REAL,
  water_sensor INTEGER, temperature_c REAL, humidity_pct REAL, mq7_raw REAL, valid INTEGER);
CREATE INDEX IF NOT EXISTS ix_gs_r ON gs_readings(device_id, ts);
CREATE TABLE IF NOT EXISTS gs_recipients(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,
  channel TEXT CHECK(channel IN('sms','whatsapp')), phone TEXT, consent_at TEXT NOT NULL,
  active INTEGER DEFAULT 1, UNIQUE(channel, phone));
CREATE TABLE IF NOT EXISTS gs_alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, device_id TEXT,
  level TEXT, message TEXT, sent INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS gs_state(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS gs_chat(id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts TEXT);
CREATE INDEX IF NOT EXISTS ix_gs_chat ON gs_chat(session, id);
"""

def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)  # CREATE IF NOT EXISTS only: additive, never destructive
    return con

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

def register_device(con, device_id, name="", kind="esp32", city=""):
    """Returns the device token ONCE; only its hash is stored."""
    if not device_id or not all(c.isalnum() or c in "-_" for c in device_id):
        raise ValueError("device id must be letters, digits, - or _")
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO gs_devices(id,name,kind,city,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                (device_id, name, kind, city, _hash(token), now_iso()))
    con.commit()
    return token

def verify_device(con, device_id, token) -> bool:
    row = con.execute("SELECT token_hash FROM gs_devices WHERE id=?", (device_id or "",)).fetchone()
    return bool(row and token and hmac.compare_digest(row["token_hash"], _hash(token)))

def validate(payload):
    """-> (clean, errors, warnings). Missing readings must be null, never 0."""
    errors, warnings, clean = [], [], {}
    if not isinstance(payload, dict):
        return {}, ["JSON root must be an object"], []
    for k, v in payload.items():
        if k == "valid":
            if isinstance(v, bool): clean["valid"] = v
            else: errors.append("'valid' must be true/false")
            continue
        if k not in FIELD_RULES:
            warnings.append(f"unknown field '{k}' ignored"); continue
        if v is None:
            clean[k] = None; continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            errors.append(f"'{k}' must be a number or null"); continue
        lo, hi, hard = FIELD_RULES[k]
        if not lo <= v <= hi:
            (errors if hard else warnings).append(f"'{k}'={v} outside {lo}-{hi}")
        clean[k] = v
    if not any(clean.get(c) is not None for c in COLS):
        errors.append("no usable reading in payload")
    return clean, errors, warnings

def insert_reading(con, device_id, clean, source="hardware", ts=None):
    if source not in SOURCES:
        raise ValueError("source must be one of " + ", ".join(SOURCES))
    ts = ts or now_iso()
    vals = [clean.get(c) for c in COLS]
    valid = 0 if clean.get("valid") is False else 1
    cur = con.execute("INSERT INTO gs_readings(device_id,ts,source,%s,valid) VALUES(?,?,?,%s,?)" %
                      (",".join(COLS), ",".join("?" * len(COLS))), [device_id, ts, source, *vals, valid])
    con.execute("UPDATE gs_devices SET last_seen=? WHERE id=?", (ts, device_id))
    con.commit()
    return cur.lastrowid, ts

def _row(r):
    d = dict(r); d["valid"] = bool(d["valid"]); return d

def latest(con, device=None):
    q, a = "SELECT * FROM gs_readings", []
    if device: q += " WHERE device_id=?"; a.append(device)
    r = con.execute(q + " ORDER BY id DESC LIMIT 1", a).fetchone()
    return _row(r) if r else None

def history(con, device=None, limit=100):
    limit = max(1, min(int(limit), 2000))
    q, a = "SELECT * FROM gs_readings", []
    if device: q += " WHERE device_id=?"; a.append(device)
    rows = con.execute(q + " ORDER BY id DESC LIMIT ?", a + [limit]).fetchall()
    return [_row(r) for r in reversed(rows)]

def devices(con, online_s=120):
    out = []
    for r in con.execute("SELECT id,name,kind,city,last_seen FROM gs_devices ORDER BY id"):
        d = dict(r)
        try: age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["last_seen"])).total_seconds()
        except Exception: age = None
        d["online"] = age is not None and age <= online_s
        out.append(d)
    return out

_wx_cache: dict = {}
def weather(city, opener=urllib.request.urlopen, ttl=300, clock=time.time):
    """Open-Meteo current weather. Third-party model data, NEVER mixed with sensor readings."""
    if city not in CITIES: raise KeyError(city)
    hit = _wx_cache.get(city)
    if hit and clock() - hit[0] < ttl: return hit[1]
    lat, lon = CITIES[city]
    url = (os.environ.get("GS_OPEN_METEO", "https://api.open-meteo.com") + "/v1/forecast?" + urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "timezone": "auto",
        "current": "temperature_2m,relative_humidity_2m,precipitation,wind_speed_10m"}))
    with opener(url, timeout=10) as resp:
        cur = json.loads(resp.read().decode())["current"]
    out = {"city": city, "temperature_c": cur.get("temperature_2m"), "humidity_pct": cur.get("relative_humidity_2m"),
           "precipitation_mm": cur.get("precipitation"), "wind_kmh": cur.get("wind_speed_10m"),
           "observed_at": cur.get("time"), "source": "Open-Meteo (model data, not a sensor)"}
    _wx_cache[city] = (clock(), out)
    return out

def legacy_import(con, legacy_path, device_id="legacy-usb"):
    """COPY new rows from the original DISASTERMATRIX SQLite (opened read-only).
    Auto-detects a table with a water_level_cm column. Returns rows copied."""
    src = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(legacy_path)), uri=True)
    src.row_factory = sqlite3.Row
    try:
        for (tbl,) in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            cols = [c[1] for c in src.execute('PRAGMA table_info("%s")' % tbl.replace('"', ""))]
            if "water_level_cm" not in cols: continue
            tcol = next((c for c in ("timestamp", "ts", "created_at", "time") if c in cols), None)
            if not tcol: continue
            key = "legacy_last:" + tbl
            row = con.execute("SELECT v FROM gs_state WHERE k=?", (key,)).fetchone()
            last = row["v"] if row else ""
            use = [c for c in COLS if c in cols]
            n, newest = 0, last
            q = 'SELECT %s,%s FROM "%s" WHERE %s>? ORDER BY %s' % (",".join(use), tcol, tbl, tcol, tcol)
            for r in src.execute(q, (last,)):
                clean = {c: r[c] for c in use if isinstance(r[c], (int, float))}
                if not any(clean.get(c) is not None for c in COLS): continue
                insert_reading(con, device_id, clean, "hardware", ts=str(r[tcol])); n += 1
                newest = max(newest, str(r[tcol]))
            if device_id and not con.execute("SELECT 1 FROM gs_devices WHERE id=?", (device_id,)).fetchone():
                con.execute("INSERT INTO gs_devices(id,name,kind,city,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                            (device_id, "Original DISASTERMATRIX USB device", "arduino", "", "-", now_iso()))
            con.execute("INSERT OR REPLACE INTO gs_state(k,v) VALUES(?,?)", (key, newest)); con.commit()
            return n
        return 0
    finally:
        src.close()

def post_reading(base_url, device_id, token, payload, opener=urllib.request.urlopen):
    """For your Streamlit/serial code: forward one reading to the API."""
    req = urllib.request.Request(base_url.rstrip("/") + "/api/ingest", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Device-Id": device_id, "X-Device-Token": token}, method="POST")
    with opener(req, timeout=10) as r:
        return json.loads(r.read().decode())

_wxa_cache: dict = {}
def _sum24(hourly, now_time):
    times, prec = hourly["time"], hourly["precipitation"]
    key = str(now_time)[:13] + ":00"
    i = times.index(key) if key in times else 0
    return sum((v or 0) for v in prec[i:i + 24])

def weather_all(opener=urllib.request.urlopen, ttl=300, clock=time.time):
    """All four cities in one call: current, next-24h rain, 7-day daily rain, river discharge (GloFAS model).
    Cached for 5 minutes. Model data from Open-Meteo, never mixed with sensor readings."""
    hit = _wxa_cache.get("all")
    if hit and clock() - hit[0] < ttl: return hit[1]
    keys = list(CITIES)
    la = ",".join(str(CITIES[k][0]) for k in keys); lo = ",".join(str(CITIES[k][1]) for k in keys)
    base = os.environ.get("GS_OPEN_METEO", "https://api.open-meteo.com")
    fbase = os.environ.get("GS_OPEN_METEO_FLOOD", "https://flood-api.open-meteo.com")
    u = (base + "/v1/forecast?latitude=%s&longitude=%s&current=temperature_2m,relative_humidity_2m,precipitation,wind_speed_10m"
         "&hourly=precipitation&daily=precipitation_sum&forecast_days=7&timezone=Asia%%2FKolkata" % (la, lo))
    with opener(u, timeout=15) as r: data = json.loads(r.read().decode())
    data = data if isinstance(data, list) else [data]
    rivers = None
    try:
        with opener(fbase + "/v1/flood?latitude=%s&longitude=%s&daily=river_discharge&forecast_days=2" % (la, lo), timeout=15) as r:
            rivers = json.loads(r.read().decode()); rivers = rivers if isinstance(rivers, list) else [rivers]
    except Exception:
        rivers = None
    cities = {}
    for i, k in enumerate(keys):
        w = data[i]; c = w["current"]; rd = None
        if rivers and rivers[i].get("daily", {}).get("river_discharge"): rd = rivers[i]["daily"]["river_discharge"][0]
        cities[k] = {"t": c.get("temperature_2m"), "h": c.get("relative_humidity_2m"), "p": c.get("precipitation"),
                     "w": c.get("wind_speed_10m"), "r24": _sum24(w["hourly"], c.get("time")), "daily": w["daily"]["precipitation_sum"],
                     "dates": w["daily"]["time"], "rd": rd, "time": c.get("time")}
    out = {"cities": cities, "source": "Open-Meteo (model data, not a sensor)", "fetched_at": now_iso()}
    _wxa_cache["all"] = (clock(), out)
    return out

def weather_city(city):
    """Current + next-24h rain for one city, from the cached all-cities call (one upstream request per 5 minutes)."""
    if city not in CITIES: raise KeyError(city)
    a = weather_all(); d = a["cities"][city]
    return {"city": city, "source": a["source"], "observed_at": d["time"], "temperature_c": d["t"], "humidity_pct": d["h"],
            "precipitation_mm": d["p"], "wind_kmh": d["w"], "next24h_mm": d["r24"]}
