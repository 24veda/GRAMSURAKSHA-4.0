"""streamlit_gs_page.py - add a "GRAMSURAKSHA" page to your existing Streamlit app.

1) Keep the API running:  uvicorn gs_api:app --port 8000
2) In app.py add "GRAMSURAKSHA" to the sidebar radio and:
       elif page == "GRAMSURAKSHA":
           from streamlit_gs_page import render; render()
3) To forward your existing USB-serial readings to the API, call forward(reading_dict) wherever app.py
   receives a parsed Arduino reading (after you register a device and set GS_DEVICE_ID / GS_DEVICE_TOKEN).
"""
import json, os, urllib.request, uuid

API = os.environ.get("GS_API_URL", "http://localhost:8000")

def _get(path):
    with urllib.request.urlopen(API + path, timeout=5) as r:
        return json.loads(r.read().decode())

def forward(reading: dict, source: str = "hardware"):
    """Fire-and-forget copy of one reading to the API. Never raises into the main app."""
    try:
        from gs_core import post_reading
        post_reading(API, os.environ["GS_DEVICE_ID"], os.environ["GS_DEVICE_TOKEN"], {**reading, "source": source})
        return True
    except Exception:
        return False

def render():
    import streamlit as st
    st.subheader("GRAMSURAKSHA 4.0")
    try:
        h = _get("/api/health")
        st.success(f"API online · alerts mode: {h['alerts_mode']}")
    except Exception as e:
        st.error(f"API not reachable at {API}. Start it with: uvicorn gs_api:app --port 8000  ({type(e).__name__})")
        return
    c1, c2 = st.columns(2)
    try:
        r = _get("/api/latest")["reading"]
        c1.metric("Latest water depth (cm)", "—" if not r or r["water_level_cm"] is None else r["water_level_cm"])
        c2.caption("Source: " + (f"{r['source']} · {r['device_id']} · {r['ts']}" if r else "no readings yet"))
        devs = _get("/api/devices")["devices"]
        if devs: st.dataframe(devs, use_container_width=True, hide_index=True)
        al = _get("/api/alerts?limit=5")["alerts"]
        if al: st.dataframe(al, use_container_width=True, hide_index=True)
    except Exception as e:
        st.warning(f"Could not read live data: {type(e).__name__}")
    st.components.v1.iframe(API + "/", height=1600, scrolling=True)


def _stream_chat(session, role, message, city="chennai"):
    """Yield text chunks from the server's /api/ai/chat (the API key never leaves the server)."""
    req = urllib.request.Request(API + "/api/ai/chat", method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"session": session, "role": role, "message": message, "city": city}).encode())
    with urllib.request.urlopen(req, timeout=90) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data: "):
                j = json.loads(line[6:])
                if "t" in j: yield j["t"]

def render_chat():
    """Add to app.py:  elif page == "GRAMSURAKSHA AI": from streamlit_gs_page import render_chat; render_chat()"""
    import streamlit as st
    st.subheader("GRAMSURAKSHA AI")
    try: ai = _get("/api/ai/status")
    except Exception as e:
        st.error(f"API not reachable at {API} ({type(e).__name__})."); return
    st.caption(f"Provider: {ai['provider']} · model: {ai['model']} · " + ("live AI" if ai["configured"] else "no API key on the server: labelled offline fallback"))
    role = st.selectbox("Agent", ["analyst", "risk", "planner", "tutor"])
    city = st.selectbox("City", ["chennai", "trichy", "pondy", "thiruvarur"])
    if "gs_sid" not in st.session_state: st.session_state.gs_sid = "st" + uuid.uuid4().hex[:20]
    if "gs_msgs" not in st.session_state: st.session_state.gs_msgs = []
    for m in st.session_state.gs_msgs:
        with st.chat_message(m["role"]): st.write(m["content"])
    q = st.chat_input("Ask about the readings, forecast, weather or the maths")
    if q:
        st.session_state.gs_msgs.append({"role": "user", "content": q})
        with st.chat_message("user"): st.write(q)
        with st.chat_message("assistant"):
            a = st.write_stream(_stream_chat(st.session_state.gs_sid + "-" + role, role, q, city))
        st.session_state.gs_msgs.append({"role": "assistant", "content": a})
    if st.button("Clear chat"):
        st.session_state.gs_msgs = []
        try:
            urllib.request.urlopen(urllib.request.Request(API + "/api/ai/clear", method="POST", headers={"Content-Type": "application/json"},
                data=json.dumps({"session": st.session_state.gs_sid + "-" + role}).encode()), timeout=5)
        except Exception: pass
