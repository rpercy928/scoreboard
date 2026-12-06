# test_serve_partial.py
#
# Tests "serve what you have": if the buffer holds LESS than the requested
# replay length, grab() returns a shorter clip (starting at the earliest
# keyframe) instead of failing. Also checks a normal request shorter than what
# is buffered. Deterministic, self-contained: it generates its own short video,
# no camera and no threads.
#
# Run:  python3 test_serve_partial.py
#
import tempfile, os
import av
from pathlib import Path
from pyav_buffer import CameraBuffer

def generate(path, seconds, fps=30):
    out = av.open(path, "w")
    st = out.add_stream("mpeg4", rate=fps)
    st.width, st.height, st.pix_fmt = 320, 240, "yuv420p"
    st.options = {"g": "30", "bf": "0"}          # keyframe every 1s, no B-frames
    import numpy as np
    for n in range(int(seconds*fps)):
        a = np.zeros((240,320,3), np.uint8); a[:, :, 1] = (n*3) % 256
        f = av.VideoFrame.from_ndarray(a, format="rgb24").reformat(format="yuv420p")
        for p in st.encode(f): out.mux(p)
    for p in st.encode(): out.mux(p)
    out.close()

class Cam:
    short_name="TEST"; long_name="synthetic"; court="court1"; rtsp_url=""; rtsp_url_safe=""

def served_len(path):
    with av.open(str(path)) as c:
        return float(c.duration / av.time_base) if c.duration else 0.0

tmp = tempfile.mkdtemp()
src = os.path.join(tmp, "src.mp4")
generate(src, seconds=12)                 # only 12s of video exists

container = av.open(src); vs = container.streams.video[0]
buf = CameraBuffer(Cam(), buffer_seconds=40, replay_seconds=30)
buf._template = vs; buf._tb = vs.time_base
for p in container.demux(vs):
    if p.dts is None: continue
    buf._append_packet(p)
print(f"buffer holds {buf.seconds_buffered:.1f}s of video")

# 1) Ask for MORE than we have (30s) -> should serve ~12s, not error.
s1, e1 = buf.grab(Path(tmp)/"more.mov", replay_seconds=30)
d1 = served_len(Path(tmp)/"more.mov")
print(f"\nrequested 30s, buffer had ~12s  -> served window {e1-s1:.1f}s, clip {d1:.1f}s")
ok1 = 10.0 <= d1 <= 13.0
print("  serve-what-you-have:", "PASS" if ok1 else "FAIL")

# 2) Ask for LESS than we have (8s) -> should serve ~8s.
s2, e2 = buf.grab(Path(tmp)/"less.mov", replay_seconds=8)
d2 = served_len(Path(tmp)/"less.mov")
print(f"requested 8s,  buffer had ~12s  -> served window {e2-s2:.1f}s, clip {d2:.1f}s")
ok2 = 7.0 <= d2 <= 9.5
print("  normal shorter request:", "PASS" if ok2 else "FAIL")

# 3) Over-long request is bounded, still serves what we have (~12s).
s3, e3 = buf.grab(Path(tmp)/"huge.mov", replay_seconds=999)
d3 = served_len(Path(tmp)/"huge.mov")
print(f"requested 999s (clamped)        -> clip {d3:.1f}s")
ok3 = 10.0 <= d3 <= 13.0
print("  clamp + serve-what-you-have:", "PASS" if ok3 else "FAIL")

container.close()
print("\n" + ("ALL PASS" if (ok1 and ok2 and ok3) else "SOME FAILED"))
raise SystemExit(0 if (ok1 and ok2 and ok3) else 1)
