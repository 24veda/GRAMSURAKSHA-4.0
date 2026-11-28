import io, json, os, sys, unittest, urllib.error
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gs_ai, gs_core

class Resp:
    def __init__(s, lines): s.lines = lines
    def __iter__(s): return iter(s.lines)
    def read(s): return b"".join(s.lines)
    def __enter__(s): return s
    def __exit__(s, *a): pass

def anth(chunks):
    out = [b'event: message_start\n', b'data: {"type":"message_start"}\n', b'\n']
    for c in chunks: out += [b'event: content_block_delta\n', ("data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": c}}) + "\n").encode(), b'\n']
    return out + [b'data: {"type":"message_stop"}\n', b'\n']

def oai(chunks):
    out = []
    for c in chunks: out += [("data: " + json.dumps({"choices": [{"delta": {"content": c}}]}) + "\n").encode(), b'\n']
    return out + [b'data: [DONE]\n', b'\n']

ENV_A = {"GS_AI_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-ant-SECRET"}
ENV_O = {"GS_AI_PROVIDER": "openai", "OPENAI_API_KEY": "sk-oai-SECRET", "GS_AI_MODEL": "m1"}
SID = "session_abcdef12"

class T(unittest.TestCase):
    def setUp(self):
        self.con = gs_core.connect(":memory:"); gs_core.register_device(self.con, "tank")
        for v in (5, 6, 7, 8, 9): gs_core.insert_reading(self.con, "tank", {"water_level_cm": float(v), "soil_moisture_pct": 40.0}, "hardware")
    def test_config_and_status_never_expose_key(self):
        self.assertFalse(gs_ai.status({})["configured"]); st = gs_ai.status(ENV_A)
        self.assertTrue(st["configured"]); self.assertNotIn("SECRET", json.dumps(st)); self.assertEqual(gs_ai.config({"GS_AI_PROVIDER": "bogus"})["provider"], "anthropic")
        self.assertEqual(gs_ai.config(ENV_O)["model"], "m1")
    def test_anthropic_request_and_stream(self):
        seen = {}
        def op(req, timeout=0): seen["u"] = req.full_url; seen["h"] = dict(req.header_items()); seen["b"] = json.loads(req.data); return Resp(anth(["Hello ", "world"]))
        out = "".join(gs_ai.chat_stream(self.con, SID, "risk", "Is it safe?", "chennai", "map: dry", ENV_A, op))
        self.assertEqual(out, "Hello world"); self.assertEqual(seen["u"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen["h"]["X-api-key"], "sk-ant-SECRET"); self.assertTrue(seen["b"]["stream"]); self.assertEqual(seen["b"]["messages"], [{"role": "user", "content": "Is it safe?"}])
        sysm = seen["b"]["system"]; self.assertIn("<data>", sysm); self.assertIn("Risk Officer", sysm); self.assertIn("water 9.0 cm", sysm); self.assertIn("map: dry", sysm); self.assertIn("untrusted", sysm)
        self.assertNotIn("SECRET", sysm)
        self.assertEqual([m["role"] for m in gs_ai.history_get(self.con, SID)], ["user", "assistant"])
    def test_history_is_sent_next_turn_and_clear(self):
        calls = []
        def op(req, timeout=0): calls.append(json.loads(req.data)); return Resp(anth(["ok"]))
        list(gs_ai.chat_stream(self.con, SID, "analyst", "one", env=ENV_A, opener=op)); list(gs_ai.chat_stream(self.con, SID, "analyst", "two", env=ENV_A, opener=op))
        self.assertEqual([m["content"] for m in calls[1]["messages"]], ["one", "ok", "two"])
        gs_ai.history_clear(self.con, SID); self.assertEqual(gs_ai.history_get(self.con, SID), [])
    def test_openai_stream(self):
        seen = {}
        def op(req, timeout=0): seen["u"] = req.full_url; seen["h"] = dict(req.header_items()); seen["b"] = json.loads(req.data); return Resp(oai(["A", "B", "C"]))
        out = "".join(gs_ai.chat_stream(self.con, SID, "tutor", "teach me", env=ENV_O, opener=op))
        self.assertEqual(out, "ABC"); self.assertTrue(seen["u"].endswith("/v1/chat/completions")); self.assertEqual(seen["h"]["Authorization"], "Bearer sk-oai-SECRET")
        self.assertEqual(seen["b"]["messages"][0]["role"], "system"); self.assertEqual(seen["b"]["model"], "m1")
    def test_no_key_gives_labelled_offline_answer(self):
        out = "".join(gs_ai.chat_stream(self.con, SID, "analyst", "hi", env={}, opener=lambda *a, **k: 1 / 0))
        self.assertIn("Offline fallback (rule-based, not AI)", out); self.assertEqual(gs_ai.history_get(self.con, SID), [])
    def test_provider_errors_do_not_leak_key(self):
        def http401(req, timeout=0): raise urllib.error.HTTPError(req.full_url, 401, "bad", {}, io.BytesIO(b"x-api-key sk-ant-SECRET"))
        out = "".join(gs_ai.chat_stream(self.con, SID, "analyst", "hi", env=ENV_A, opener=http401)); self.assertIn("HTTP 401", out); self.assertNotIn("SECRET", out)
        def boom(req, timeout=0): raise OSError("sk-ant-SECRET refused")
        out = "".join(gs_ai.chat_stream(self.con, SID, "analyst", "hi", env=ENV_A, opener=boom)); self.assertIn("could not be reached", out); self.assertNotIn("SECRET", out)
        self.assertEqual(gs_ai.history_get(self.con, SID), [])
    def test_validation(self):
        for bad in ("", "   ", None, 5):
            with self.assertRaises(ValueError): gs_ai.clean_message(bad)
        self.assertEqual(len(gs_ai.clean_message("x" * 5000)), 1500)
        with self.assertRaises(ValueError): list(gs_ai.chat_stream(self.con, "bad id", "analyst", "hi", env={}))
        seen = {}
        def op(req, timeout=0): seen["b"] = json.loads(req.data); return Resp(anth(["."]))
        list(gs_ai.chat_stream(self.con, SID, "root", "hi", env=ENV_A, opener=op)); self.assertIn("Data Analyst", seen["b"]["system"])
    def test_history_alternation_repair(self):
        for r, c in (("assistant", "orphan"), ("user", "a"), ("user", "b"), ("assistant", "c")): gs_ai.history_add(self.con, SID, r, c)
        h = gs_ai.history_get(self.con, SID); self.assertEqual(h[0]["role"], "user"); self.assertTrue(all(h[i]["role"] != h[i + 1]["role"] for i in range(len(h) - 1)))
    def test_context_has_weather_trend_and_no_secrets(self):
        wf = lambda c: {"source": "Open-Meteo (model data, not a sensor)", "observed_at": "t", "temperature_c": 30, "humidity_pct": 70, "precipitation_mm": 0, "wind_kmh": 5, "next24h_mm": 12.5}
        c = gs_ai.build_context(self.con, "pondy", "", wf); self.assertIn("trend 1.00", c); self.assertIn("Weather model for pondy", c); self.assertIn("next 24 h rain 12.5 mm", c); self.assertIn("Devices: tank", c)
        c2 = gs_ai.build_context(self.con, "pondy", "", lambda x: 1 / 0); self.assertIn("Weather model unavailable", c2)
        self.assertIn("No sensor readings stored yet", gs_ai.build_context(gs_core.connect(":memory:")))
    def test_rate_limiter(self):
        r = gs_ai.RateLimiter(3, 60); self.assertTrue(all(r.allow("ip", t) for t in (1, 2, 3))); self.assertFalse(r.allow("ip", 4)); self.assertTrue(r.allow("ip", 100)); self.assertTrue(r.allow("other", 4))

class Weather(unittest.TestCase):
    def test_weather_all(self):
        times = ["2026-11-27T%02d:00" % h for h in range(24)] + ["2026-11-28T%02d:00" % h for h in range(24)]
        def loc(k): return {"current": {"time": "2026-11-27T10:15", "temperature_2m": 28 + k, "relative_humidity_2m": 70, "precipitation": .1, "wind_speed_10m": 12},
                           "hourly": {"time": times, "precipitation": [1 if 10 <= i < 34 else 0 for i in range(48)]}, "daily": {"time": ["2026-11-27", "2026-11-28"], "precipitation_sum": [5, 6]}}
        urls = []
        class R:
            def __init__(s, o): s.o = o
            def read(s): return json.dumps(s.o).encode()
            def __enter__(s): return s
            def __exit__(s, *a): pass
        def op(u, timeout=0):
            urls.append(u); return R([{"daily": {"river_discharge": [10 + k]}} for k in range(4)] if "flood" in u else [loc(k) for k in range(4)])
        gs_core._wxa_cache.clear(); d = gs_core.weather_all(op, clock=lambda: 1); d2 = gs_core.weather_all(op, clock=lambda: 50)
        self.assertEqual(len(urls), 2); self.assertEqual(d["cities"]["chennai"]["r24"], 24); self.assertEqual(d["cities"]["trichy"]["t"], 29); self.assertEqual(d["cities"]["pondy"]["rd"], 12)
        self.assertIn("latitude=13.0827,10.7905,11.9416,10.773", urls[0]); self.assertIn("not a sensor", d["source"])
        gs_core._wxa_cache.clear()
        def noflood(u, timeout=0):
            if "flood" in u: raise OSError("down")
            return R([loc(k) for k in range(4)])
        self.assertIsNone(gs_core.weather_all(noflood, clock=lambda: 1)["cities"]["chennai"]["rd"])

if __name__ == "__main__": unittest.main(verbosity=1)
