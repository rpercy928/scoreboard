# test_fake_camera.py
#
# METHOD 2 — testing the real supervised loop with a FAKE camera.
#
# This runs the actual CameraBuffer thread — the real reconnect loop, backoff,
# and state machine — but instead of a real RTSP stream it uses a stand-in
# "camera" we control with two switches:
#
#     ctrl.up          True  = camera is streaming
#                      False = camera is gone (open fails / stream drops)
#     ctrl.inject_gap  True  = camera goes silent once (a "soft stall")
#
# By flipping those switches we simulate a PoE unplug, a mid-stream drop, and a
# soft stall — WITHOUT any real hardware. The DOWN gate is shrunk to 1 second so
# a full up -> reconnecting -> down -> recover cycle happens in a few seconds.
#
# Method 2 tests the WIRING (does a drop actually trigger reconnect? does
# persistence actually reach DOWN? does recovery return to UP?). It needs no
# real video: the buffer only files packets and checks state, so the packet
# bytes here are throwaway.
#
# Run it:   python3 test_fake_camera.py
#
import time
from fractions import Fraction

import av
from pyav_buffer import CameraBuffer, CamState

TB = Fraction(1, 15360)        # a made-up time base; 512 ticks = 1 frame @ 30fps


class Ctrl:
    """The switches that drive the fake camera."""
    def __init__(self, age_limit):
        self.up = True            # is the camera streaming?
        self.inject_gap = False   # cause one long silence (soft stall)?
        self.n = 0                # frame counter -> timestamps + keyframe cadence
        self.age_limit = age_limit


class FakeCamera:
    """Stands in for one RTSP connection. Behavior is driven by `ctrl`.
    Raising av.FFmpegError is how a real dropped/absent camera shows up."""
    def __init__(self, ctrl):
        if not ctrl.up:
            raise av.FFmpegError(1, "camera unreachable (simulated)")
        self.ctrl = ctrl

    def packets(self):
        c = self.ctrl
        while True:
            if not c.up:
                raise av.FFmpegError(1, "stream dropped (simulated)")
            if c.inject_gap:                     # one long silence -> soft stall
                c.inject_gap = False
                time.sleep(c.age_limit * 2)
            p = av.Packet(b"\x00\x00\x00\x01")   # bytes don't matter for Method 2
            p.pts = c.n * 512
            p.dts = c.n * 512
            p.time_base = TB
            p.is_keyframe = (c.n % 30 == 0)
            c.n += 1
            yield p
            time.sleep(1 / 120)                  # ~2x real time, fast

    def close(self):
        pass


class Cam:                # a minimal stand-in for a real Camera config object
    short_name = "TEST"; long_name = "fake camera"; court = "court1"
    rtsp_url = ""; rtsp_url_safe = ""


def make_buffer(ctrl, transitions):
    """A CameraBuffer wired to the fake camera, with fast test thresholds."""
    def on_change(buf, old, new, reason):
        transitions.append(new.value)
        print(f"    {time.strftime('%H:%M:%S')}  {old.value:12} -> {new.value:12}  ({reason})")

    buf = CameraBuffer(
        Cam(), buffer_seconds=40, replay_seconds=30,
        on_state_change=on_change,
        source_factory=lambda: FakeCamera(ctrl),   # <-- fake, not RTSP
        age_limit=ctrl.age_limit, down_after=1.0,   # 1s DOWN gate for the test
        backoff_schedule=[0.0, 0.15, 0.15, 0.15],   # fast retries
        startup_jitter_max=0.0,
    )
    buf._tb = TB          # the fake source doesn't set this; do it here
    return buf


def scenario_hard_drop():
    print("\n=== Scenario A: camera drops, stays down, then recovers ===")
    ctrl = Ctrl(age_limit=0.4)
    trans = []
    buf = make_buffer(ctrl, trans)
    buf.start()

    time.sleep(0.5)
    print(f"  streaming...           state = {buf.status()['state']}")
    print("  >> UNPLUG (camera gone)")
    ctrl.up = False
    time.sleep(1.8)
    print(f"  past the 1s down gate   state = {buf.status()['state']}")
    print("  >> PLUG BACK IN")
    ctrl.up = True
    time.sleep(0.8)
    print(f"  recovered               state = {buf.status()['state']}")
    buf.stop()

    print(f"  transitions: {trans}")
    ok = ("up" in trans and "reconnecting" in trans and "down" in trans
          and trans[-1] == "up")
    print("  Scenario A:", "PASS" if ok else "FAIL")
    return ok


def scenario_soft_stall():
    print("\n=== Scenario B: soft stall (silence, no error) then recovers ===")
    ctrl = Ctrl(age_limit=0.4)
    trans = []
    buf = make_buffer(ctrl, trans)
    buf.start()

    time.sleep(0.4)
    print(f"  streaming...           state = {buf.status()['state']}")
    print("  >> inject one long silence (no hard error)")
    ctrl.inject_gap = True
    time.sleep(1.2)
    print(f"  after stall + recover   state = {buf.status()['state']}")
    buf.stop()

    print(f"  transitions: {trans}")
    ok = ("up" in trans and "reconnecting" in trans and trans[-1] == "up")
    print("  Scenario B:", "PASS" if ok else "FAIL")
    return ok


if __name__ == "__main__":
    a = scenario_hard_drop()
    b = scenario_soft_stall()
    print("\n" + ("ALL PASS" if (a and b) else "SOME FAILED"))
    raise SystemExit(0 if (a and b) else 1)
