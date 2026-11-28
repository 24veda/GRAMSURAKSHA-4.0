"""gs_alerts.py - trend-based alert rules and SMS/WhatsApp delivery (stdlib only).

Safe defaults: DRY-RUN unless GS_ALERTS_ENABLED=1 and Twilio credentials are set.
Recipients must exist in gs_recipients with a recorded consent time (admin-managed).
Educational prototype: messages say so and never claim to be an official warning.
"""
from __future__ import annotations
import base64, json, os, re, time, urllib.parse, urllib.request
from dataclasses import dataclass
import gs_core

PHONE = re.compile(r"^\+[1-9]\d{7,14}$")

def regress(y):
    n = len(y); sx = sum(range(n)); sy = sum(y)
    sxy = sum(i * v for i, v in enumerate(y)); sxx = sum(i * i for i in range(n))
    den = n * sxx - sx * sx
    if not den: return 0.0, (y[0] if y else 0.0)
    m = (n * sxy - sx * sy) / den
    return m, (sy - m * sx) / n

def forecast(y, k=10, thr=18.0):
    """Same straight-line trend as the web page. Returns (slope, eta_readings|None)."""
    m, b = regress(y); last = y[-1]
    eta = int(-(-(thr - last) // m)) if m > 0.005 and last < thr else None
    return m, eta

@dataclass
class Rule:
    level_cm: float = 18.0
    rearm_ratio: float = 0.8
    lookahead: int = 10
    cooldown_s: int = 1800
    min_points: int = 5
    min_slope: float = 0.05

def decide(values, active, last_sent, now, rule=Rule()):
    if len(values) < rule.min_points:
        return {"action": "none", "reason": "not enough readings"}
    v = values[-30:]; last = v[-1]; slope, eta = forecast(v, rule.lookahead, rule.level_cm)
    level = reason = None
    if last >= rule.level_cm:
        level, reason = "critical", f"water depth {last:.1f} cm is at or above the {rule.level_cm:.0f} cm alert level"
    elif eta is not None and eta <= rule.lookahead and slope >= rule.min_slope:
        level, reason = "warning", f"rising {slope:.2f} cm per reading, about {eta} readings from the {rule.level_cm:.0f} cm alert level"
    if level:
        if not active: return {"action": "send", "level": level, "reason": reason, "slope": slope}
        if level == "critical" and now - last_sent >= rule.cooldown_s:
            return {"action": "send", "level": level, "reason": "still above alert level: " + reason, "slope": slope}
        return {"action": "none", "reason": "already alerted"}
    if active and last < rule.level_cm * rule.rearm_ratio:
        return {"action": "clear", "reason": "water fell below re-arm level"}
    return {"action": "none", "reason": "no trigger"}

def build_message(device, level, reason):
    head = "ALERT" if level == "critical" else "WARNING"
    return (f"GRAMSURAKSHA {head} ({device}): {reason}. Educational prototype, not an official warning. "
            "Follow local authorities and IMD.")[:600]

class DryRun:
    mode = "dry-run"
    def __init__(self): self.sent = []
    def send(self, channel, to, body):
        self.sent.append((channel, to, body)); return {"ok": True, "dry_run": True}

class Twilio:
    mode = "live"
    def __init__(self, sid, token, from_sms, from_wa, opener=urllib.request.urlopen):
        self.sid, self.token, self.from_sms, self.from_wa, self.opener = sid, token, from_sms, from_wa, opener
    def send(self, channel, to, body):
        wa = channel == "whatsapp"
        data = urllib.parse.urlencode({"To": ("whatsapp:" if wa else "") + to,
            "From": ("whatsapp:" + self.from_wa) if wa else self.from_sms, "Body": body}).encode()
        auth = base64.b64encode(f"{self.sid}:{self.token}".encode()).decode()
        req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json",
            data=data, headers={"Authorization": "Basic " + auth}, method="POST")
        try:
            with self.opener(req, timeout=15) as r:
                return {"ok": r.status in (200, 201), "status": r.status}
        except Exception as e:  # never leak credentials
            return {"ok": False, "error": type(e).__name__}

def make_sender(env=os.environ):
    if env.get("GS_ALERTS_ENABLED") == "1" and env.get("TWILIO_ACCOUNT_SID") and env.get("TWILIO_AUTH_TOKEN") \
            and (env.get("TWILIO_FROM_SMS") or env.get("TWILIO_FROM_WHATSAPP")):
        return Twilio(env["TWILIO_ACCOUNT_SID"], env["TWILIO_AUTH_TOKEN"],
                      env.get("TWILIO_FROM_SMS", ""), env.get("TWILIO_FROM_WHATSAPP", ""))
    return DryRun()

def add_recipient(con, name, channel, phone, consent=True):
    if not PHONE.match(phone or ""): raise ValueError("phone must be E.164, e.g. +919876543210")
    if channel not in ("sms", "whatsapp"): raise ValueError("channel must be sms or whatsapp")
    if not consent: raise ValueError("recipient consent is required")
    con.execute("INSERT OR REPLACE INTO gs_recipients(name,channel,phone,consent_at,active) VALUES(?,?,?,?,1)",
                (name, channel, phone, gs_core.now_iso())); con.commit()

def run_cycle(con, sender, rule=Rule(), now=None):
    """Evaluate every device once. Simulated readings never trigger alerts."""
    now = now or time.time(); events = []
    for d in con.execute("SELECT id FROM gs_devices").fetchall():
        rows = con.execute("SELECT water_level_cm FROM gs_readings WHERE device_id=? AND valid=1 AND source IN('hardware','manual') "
                           "AND water_level_cm IS NOT NULL ORDER BY id DESC LIMIT 30", (d["id"],)).fetchall()
        vals = [r[0] for r in reversed(rows)]
        st = con.execute("SELECT v FROM gs_state WHERE k=?", ("alert:" + d["id"],)).fetchone()
        s = json.loads(st["v"]) if st else {"active": False, "last": 0}
        dec = decide(vals, s["active"], s["last"], now, rule)
        if dec["action"] == "send":
            msg = build_message(d["id"], dec["level"], dec["reason"]); ok = 0
            for r in con.execute("SELECT channel,phone FROM gs_recipients WHERE active=1 AND consent_at IS NOT NULL"):
                if sender.send(r["channel"], r["phone"], msg).get("ok"): ok += 1
            con.execute("INSERT INTO gs_alerts(ts,device_id,level,message,sent,detail) VALUES(?,?,?,?,?,?)",
                        (gs_core.now_iso(), d["id"], dec["level"], msg, ok, sender.mode))
            s = {"active": True, "last": now}; events.append({"device": d["id"], **dec, "sent": ok, "mode": sender.mode})
        elif dec["action"] == "clear":
            s["active"] = False; events.append({"device": d["id"], **dec})
        con.execute("INSERT OR REPLACE INTO gs_state(k,v) VALUES(?,?)", ("alert:" + d["id"], json.dumps(s)))
    con.commit(); return events
