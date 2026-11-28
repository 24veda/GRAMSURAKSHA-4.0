import json, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gs_core, gs_alerts, fetch_elevation as fe

class R:
    status = 201
    def __init__(s, b=b'{"id":1}'): s.b = b
    def read(s): return s.b
    def __enter__(s): return s
    def __exit__(s, *a): pass

class Core(unittest.TestCase):
    def setUp(self): self.con = gs_core.connect(":memory:")
    def test_device_token(self):
        t = gs_core.register_device(self.con, "tank-1", "Tank", "esp32", "chennai")
        self.assertTrue(gs_core.verify_device(self.con, "tank-1", t))
        self.assertFalse(gs_core.verify_device(self.con, "tank-1", t + "x"))
        self.assertFalse(gs_core.verify_device(self.con, "nope", t))
        self.assertNotIn(t, json.dumps([dict(r) for r in self.con.execute("SELECT * FROM gs_devices")]))
        with self.assertRaises(ValueError): gs_core.register_device(self.con, "bad id!")
    def test_validate(self):
        c, e, w = gs_core.validate({"water_level_cm": 5.4, "soil_moisture_pct": None, "temperature_c": 60, "foo": 1, "valid": True})
        self.assertEqual(e, []); self.assertEqual(len(w), 2); self.assertIsNone(c["soil_moisture_pct"])
        self.assertTrue(gs_core.validate({"soil_moisture_pct": 140})[1])
        self.assertTrue(gs_core.validate({"water_level_cm": "5"})[1])
        self.assertTrue(gs_core.validate({"water_level_cm": True})[1])
        self.assertTrue(gs_core.validate({"water_level_cm": float("nan")})[1])
        self.assertTrue(gs_core.validate({})[1]); self.assertTrue(gs_core.validate([1])[1])
        self.assertTrue(gs_core.validate({"water_level_cm": None})[1])
    def test_insert_latest_history(self):
        gs_core.register_device(self.con, "d1")
        for i in range(5): gs_core.insert_reading(self.con, "d1", {"water_level_cm": float(i), "valid": True}, "hardware")
        self.assertEqual(gs_core.latest(self.con)["water_level_cm"], 4.0)
        h = gs_core.history(self.con, "d1", 3); self.assertEqual([r["water_level_cm"] for r in h], [2.0, 3.0, 4.0])
        self.assertTrue(gs_core.devices(self.con)[0]["online"])
        with self.assertRaises(ValueError): gs_core.insert_reading(self.con, "d1", {"water_level_cm": 1}, "bogus")
        self.assertIsNone(gs_core.latest(self.con, "none"))
    def test_weather(self):
        calls = []
        def op(url, timeout=0):
            calls.append(url); return R(json.dumps({"current": {"temperature_2m": 30.1, "relative_humidity_2m": 70, "precipitation": 0.2, "wind_speed_10m": 12, "time": "2026-11-27T10:00"}}).encode())
        gs_core._wx_cache.clear()
        a = gs_core.weather("chennai", op, clock=lambda: 100); gs_core.weather("chennai", op, clock=lambda: 150)
        self.assertEqual(len(calls), 1); self.assertEqual(a["temperature_c"], 30.1); self.assertIn("not a sensor", a["source"])
        self.assertIn("latitude=13.0827", calls[0])
        with self.assertRaises(KeyError): gs_core.weather("paris", op)
    def test_legacy_import_is_readonly_copy(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "old.db"); s = sqlite3.connect(p)
        s.execute("CREATE TABLE readings(id INTEGER, timestamp TEXT, water_level_cm REAL, soil_moisture_pct REAL, note TEXT)")
        s.executemany("INSERT INTO readings VALUES(?,?,?,?,?)", [(1, "2026-01-01T00:00:01", 3.0, 40.0, "a"), (2, "2026-01-01T00:00:02", None, None, "b"), (3, "2026-01-01T00:00:03", 4.5, 41.0, "c")]); s.commit(); s.close()
        before = open(p, "rb").read()
        self.assertEqual(gs_core.legacy_import(self.con, p), 2)
        self.assertEqual(gs_core.legacy_import(self.con, p), 0)
        self.assertEqual(open(p, "rb").read(), before)
        self.assertEqual(gs_core.latest(self.con)["water_level_cm"], 4.5)
    def test_post_reading(self):
        seen = {}
        def op(req, timeout=0): seen["h"] = dict(req.header_items()); seen["u"] = req.full_url; return R()
        self.assertEqual(gs_core.post_reading("http://x:8000/", "d", "tok", {"water_level_cm": 1}, op)["id"], 1)
        self.assertEqual(seen["u"], "http://x:8000/api/ingest"); self.assertEqual(seen["h"]["X-device-token"], "tok")

class Alerts(unittest.TestCase):
    def test_forecast_matches_page(self):
        m, eta = gs_alerts.forecast([5, 6, 7, 8, 9, 10], 10, 18); self.assertAlmostEqual(m, 1.0); self.assertEqual(eta, 8)
        self.assertIsNone(gs_alerts.forecast([9, 9, 9], 5, 18)[1])
    def test_decide(self):
        D = gs_alerts.decide; r = gs_alerts.Rule()
        self.assertEqual(D([1, 2], False, 0, 0, r)["action"], "none")
        w = D([5, 6, 7, 8, 9, 10], False, 0, 0, r); self.assertEqual((w["action"], w["level"]), ("send", "warning"))
        c = D([15, 16, 17, 18, 19], False, 0, 0, r); self.assertEqual((c["action"], c["level"]), ("send", "critical"))
        self.assertEqual(D([15, 16, 17, 18, 19], True, 0, 100, r)["action"], "none")
        self.assertEqual(D([15, 16, 17, 18, 19], True, 0, 2000, r)["action"], "send")
        self.assertEqual(D([10, 9, 8, 7, 6], True, 0, 0, r)["action"], "clear")
        self.assertEqual(D([9, 9, 9, 9, 9], False, 0, 0, r)["action"], "none")
    def test_cycle_and_consent(self):
        con = gs_core.connect(":memory:"); gs_core.register_device(con, "tank"); sender = gs_alerts.DryRun()
        gs_alerts.add_recipient(con, "A", "sms", "+919876543210"); gs_alerts.add_recipient(con, "B", "whatsapp", "+919876543211")
        for bad in (("x", "sms", "9876543210"), ("x", "fax", "+919876543210")):
            with self.assertRaises(ValueError): gs_alerts.add_recipient(con, *bad)
        with self.assertRaises(ValueError): gs_alerts.add_recipient(con, "x", "sms", "+919876543210", consent=False)
        for i in range(8): gs_core.insert_reading(con, "tank", {"water_level_cm": 4.0 + i}, "simulation")
        self.assertEqual(gs_alerts.run_cycle(con, sender, now=1000), [])
        for i in range(8): gs_core.insert_reading(con, "tank", {"water_level_cm": 4.0 + i}, "hardware")
        ev = gs_alerts.run_cycle(con, sender, now=1000); self.assertEqual(ev[0]["sent"], 2); self.assertEqual(len(sender.sent), 2)
        self.assertIn("not an official warning", sender.sent[0][2])
        self.assertEqual(gs_alerts.run_cycle(con, sender, now=1010), [])
        for v in (4, 3, 3, 2, 2, 2): gs_core.insert_reading(con, "tank", {"water_level_cm": float(v)}, "hardware")
        self.assertEqual(gs_alerts.run_cycle(con, sender, now=2000)[0]["action"], "clear")
        self.assertEqual(con.execute("SELECT COUNT(*) FROM gs_alerts").fetchone()[0], 1)
    def test_twilio_request(self):
        seen = {}
        def op(req, timeout=0): seen["b"] = req.data.decode(); seen["a"] = req.get_header("Authorization"); return R()
        t = gs_alerts.Twilio("AC1", "secret", "+1555", "+1556", op)
        self.assertTrue(t.send("whatsapp", "+919876543210", "hi")["ok"])
        self.assertIn("whatsapp%3A%2B919876543210", seen["b"]); self.assertIn("From=whatsapp%3A%2B1556", seen["b"]); self.assertTrue(seen["a"].startswith("Basic "))
        def boom(req, timeout=0): raise OSError("net secret")
        r = gs_alerts.Twilio("AC1", "secret", "+1555", "", boom).send("sms", "+919876543210", "hi")
        self.assertFalse(r["ok"]); self.assertNotIn("secret", json.dumps(r))
    def test_make_sender_defaults_to_dry_run(self):
        self.assertEqual(gs_alerts.make_sender({}).mode, "dry-run")
        self.assertEqual(gs_alerts.make_sender({"GS_ALERTS_ENABLED": "1", "TWILIO_ACCOUNT_SID": "a"}).mode, "dry-run")
        self.assertEqual(gs_alerts.make_sender({"GS_ALERTS_ENABLED": "1", "TWILIO_ACCOUNT_SID": "a", "TWILIO_AUTH_TOKEN": "b", "TWILIO_FROM_SMS": "+1"}).mode, "live")

class Elev(unittest.TestCase):
    def test_grid(self):
        pts = fe.grid_coords(13.0827, 80.2707)
        self.assertEqual(len(pts), 2304)
        self.assertGreater(pts[0][0], pts[-1][0]); self.assertLess(pts[0][1], pts[47][1])
        self.assertAlmostEqual((pts[0][0] - pts[48][0]) * 111320, 100, delta=1)
        self.assertAlmostEqual((pts[1][1] - pts[0][1]) * 111320 * 0.9740, 100, delta=1.5)
    def test_build_with_fake_api(self):
        calls = []
        def fake(lats, lons):
            calls.append(len(lats)); assert len(lats) <= 100
            return [(lo - 78) * 10 + la for la, lo in zip(lats, lons)]
        p = os.path.join(tempfile.mkdtemp(), "t.js"); d = fe.build(fake, p)
        self.assertEqual(sum(calls), 4 * 2304); self.assertTrue(all(len(v["h"]) == 2304 for v in d.values()))
        txt = open(p).read(); self.assertTrue(txt.startswith("/* generated"))
        js = json.loads(txt.split("window.GS_TERRAIN=")[1].rstrip().rstrip(";"))
        self.assertEqual(set(js), {"chennai", "trichy", "pondy", "thiruvarur"})
        self.assertGreater(js["chennai"]["h"][47], js["chennai"]["h"][0])
    def test_short_response_is_error(self):
        with self.assertRaises(RuntimeError): fe.fetch_city(13, 80, lambda a, b: [1.0])

if __name__ == "__main__": unittest.main(verbosity=1)
