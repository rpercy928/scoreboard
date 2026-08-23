# test_replay_endpoint.py
#
# Step 4, Layer 2 — the /replay endpoint via FastAPI's TestClient. No camera,
# no network: a synthetic-filled buffer stands in, so every status code, the
# auth gate, the content type, and serve-what-you-have are checked deterministically.
#
# Run:  python3 test_replay_endpoint.py
#
import io, os, tempfile
import numpy as np
import av
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pyav_buffer import CameraBuffer
from buffer_api import make_buffer_router

TOKEN = "secret-token"


def synth_buffer(seconds):
    tmp = tempfile.mkdtemp(); src = os.path.join(tmp, "s.mp4")
    out = av.open(src, "w"); st = out.add_stream("mpeg4", rate=30)
    st.width, st.height, st.pix_fmt = 320, 240, "yuv420p"
    st.options = {"g": "30", "bf": "0"}
    for n in range(seconds * 30):
        a = np.zeros((240, 320, 3), np.uint8); a[:, :, 2] = (n * 3) % 256
        f = av.VideoFrame.from_ndarray(a, format="rgb24").reformat(format="yuv420p")
        for p in st.encode(f): out.mux(p)
    for p in st.encode(): out.mux(p)
    out.close()
    class Cam: short_name="TEST"; long_name="synthetic"; court="court1"; rtsp_url=""; rtsp_url_safe=""
    c = av.open(src); vs = c.streams.video[0]
    buf = CameraBuffer(Cam(), 40, 30); buf._template = vs; buf._tb = vs.time_base
    for p in c.demux(vs):
        if p.dts is None: continue
        buf._append_packet(p)
    return buf, c


results = []
def check(name, cond):
    results.append(cond)
    print(f"  [{'ok  ' if cond else 'FAIL'}] {name}")


# --- app 1: token required, one full buffer + one empty (not-ready) buffer ---
full, _c1 = synth_buffer(30)

class EmptyCam: short_name="EMPTY"; long_name=""; court="court1"; rtsp_url=""; rtsp_url_safe=""
empty = CameraBuffer(EmptyCam(), 40, 30)   # never fed -> is_ready False

def provider(cam):
    return {"C1NB": full, "EMPTY": empty}.get(cam)

app = FastAPI(); app.include_router(make_buffer_router(provider, token=TOKEN))
client = TestClient(app)
H = {"Authorization": f"Bearer {TOKEN}"}

print("=== status codes + auth ===")
r = client.get("/replay", params={"cam": "C1NB", "seconds": 30}, headers=H)
check("200 for a valid request", r.status_code == 200)
check("Content-Type is video/quicktime", r.headers.get("content-type") == "video/quicktime")
try:
    with av.open(io.BytesIO(r.content)) as m:
        dur = float(m.duration / av.time_base)
    check("body is a playable ~30s mov", 25 <= dur <= 32)
except Exception:
    check("body is a playable ~30s mov", False)
check("X-Replay-Window header present", r.headers.get("x-replay-window") is not None)

check("404 for unknown camera",
      client.get("/replay", params={"cam": "NOPE", "seconds": 30}, headers=H).status_code == 404)
check("400 for seconds below range",
      client.get("/replay", params={"cam": "C1NB", "seconds": 5}, headers=H).status_code == 400)
check("400 for seconds above range",
      client.get("/replay", params={"cam": "C1NB", "seconds": 40}, headers=H).status_code == 400)
check("503 for a not-ready buffer",
      client.get("/replay", params={"cam": "EMPTY", "seconds": 30}, headers=H).status_code == 503)
check("401 when no token is sent",
      client.get("/replay", params={"cam": "C1NB", "seconds": 30}).status_code == 401)
check("403 when the token is wrong",
      client.get("/replay", params={"cam": "C1NB", "seconds": 30},
                 headers={"Authorization": "Bearer nope"}).status_code == 403)

# --- app 2: no token (open), thin buffer -> serve what you have ---
print("\n=== serve-what-you-have ===")
thin, _c2 = synth_buffer(12)
app2 = FastAPI(); app2.include_router(make_buffer_router(lambda c: thin if c == "C1NB" else None, token=""))
client2 = TestClient(app2)
r = client2.get("/replay", params={"cam": "C1NB", "seconds": 30})
dur2 = 0.0
if r.status_code == 200:
    with av.open(io.BytesIO(r.content)) as m:
        dur2 = float(m.duration / av.time_base)
check("request 30s from a 12s buffer -> 200 with a ~12s clip",
      r.status_code == 200 and 10 <= dur2 <= 13)

_c1.close(); _c2.close()
print("\n" + ("ALL PASS" if all(results) else "SOME FAILED"))
raise SystemExit(0 if all(results) else 1)
