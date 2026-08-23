# test_replay_unit.py
#
# Step 4, Layer 1 — no server, no camera.
#   Part A: clip_status_code() is a pure function (like next_state) — check
#           every request maps to the right HTTP code.
#   Part B: grab_bytes() writing .mov/qt still produces a valid clip (the
#           format-change proof), from a synthetic source.
#
# Run:  python3 test_replay_unit.py
#
import io, os, tempfile
import numpy as np
import av
from pyav_buffer import CameraBuffer, REPLAY_SECONDS_MIN, REPLAY_SECONDS_MAX
from buffer_api import clip_status_code

print("=== Part A: request classification ===")
CASES = [
    # (seconds, cam_known, buffer_ready) -> expected code
    (30, True,  True,  200),
    (30, False, True,  404),   # unknown camera
    (30, True,  False, 503),   # buffer not ready
    (5,  True,  True,  400),   # below min
    (40, True,  True,  400),   # above max
    (REPLAY_SECONDS_MIN, True, True, 200),
    (REPLAY_SECONDS_MAX, True, True, 200),
    (9,  False, False, 400),   # bad length is checked before unknown cam
]
a_ok = True
for sec, known, ready, exp in CASES:
    got = clip_status_code(sec, known, ready)
    if got != exp: a_ok = False
    print(f"  [{'ok  ' if got==exp else 'FAIL'}] seconds={sec:<3} known={known!s:5} "
          f"ready={ready!s:5} -> {got} (expected {exp})")
print("  Part A:", "PASS" if a_ok else "FAIL")


print("\n=== Part B: grab_bytes produces a valid .mov ===")
def synth_buffer(seconds=12):
    tmp = tempfile.mkdtemp(); src = os.path.join(tmp, "s.mp4")
    out = av.open(src, "w"); st = out.add_stream("mpeg4", rate=30)
    st.width, st.height, st.pix_fmt = 320, 240, "yuv420p"
    st.options = {"g": "30", "bf": "0"}
    for n in range(seconds * 30):
        a = np.zeros((240, 320, 3), np.uint8); a[:, :, 1] = (n * 3) % 256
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
    return buf, c   # keep container open (it's the remux template)

buf, _c = synth_buffer(12)
data, s, e = buf.grab_bytes(replay_seconds=10)
with av.open(io.BytesIO(data)) as m:
    v = m.streams.video[0]
    dur = round(float(m.duration / av.time_base), 2)
    audio = len(m.streams.audio)
    first_key = None
    for p in m.demux(v):
        if p.dts is None: continue
        first_key = bool(p.is_keyframe); break
brand = data[8:12]
print(f"  brand={brand}  dur={dur}s  audio={audio}  first_key={first_key}  bytes={len(data)}")
b_ok = (brand == b"qt  " and audio == 0 and first_key and 9.0 <= dur <= 11.0)
print("  Part B:", "PASS" if b_ok else "FAIL")
_c.close()

print("\n" + ("ALL PASS" if (a_ok and b_ok) else "SOME FAILED"))
raise SystemExit(0 if (a_ok and b_ok) else 1)
