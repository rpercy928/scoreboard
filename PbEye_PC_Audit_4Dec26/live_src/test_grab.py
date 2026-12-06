# test_grab.py
#
# Re-verify the rolling buffer + grab (old step 2d / the plan's step-3 clean-MP4
# check) against a REAL camera. It:
#   1. starts one CameraBuffer on a camera (default: first enabled, or pass a
#      short name like C1NB),
#   2. waits for the buffer to fill to the target length,
#   3. grabs grab1.mov (30 s), waits ~20 s, grabs grab2.mov (30 s),
#   4. prints each clip's covered source window and its properties.
#
# Then PLAY both files: each should be ~30 s, start clean on a keyframe, and —
# because they were taken 20 s apart from a rolling buffer — show DIFFERENT
# moments. That difference is the proof the buffer is actually rolling.
#
# Needs: pyav_buffer.py + config files present, and the camera reachable on the
# subnet (same prerequisites as the 2e hardware test).
#
# Run:
#     python3 test_grab.py                 # first enabled camera, 30 s clips, 20 s apart
#     python3 test_grab.py C1NB
#     python3 test_grab.py C1NB --gap 20 --length 30
#
import sys
import time
from pathlib import Path

import av
from camera_config import load_cameras, CameraConfigError
from pyav_buffer import CameraBuffer


def describe(path: Path) -> str:
    """Reopen a written clip and report the things step 3 cares about."""
    with av.open(str(path)) as c:
        v = c.streams.video[0]
        dur = float(c.duration / av.time_base) if c.duration else 0.0
        wxh = f"{v.codec_context.width}x{v.codec_context.height}"
        audio = len(c.streams.audio) > 0
        first_key = False
        for p in c.demux(v):
            if p.dts is None:
                continue
            first_key = bool(p.is_keyframe)
            break
    size = path.stat().st_size / 1024.0
    return (f"      {wxh}, {dur:.2f}s, {size:.0f} KB, "
            f"starts-on-keyframe={first_key}, audio={'yes' if audio else 'no'}")


def main() -> int:
    short_name = None
    gap = 20.0
    length = 30.0
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--gap":
            i += 1; gap = float(args[i])
        elif a == "--length":
            i += 1; length = float(args[i])
        elif not a.startswith("-"):
            short_name = a
        i += 1

    try:
        cfg = load_cameras()
    except CameraConfigError as e:
        print("Config problem:\n"); print(e); return 1

    # Pick the camera.
    cam = None
    for c in cfg.cameras:
        if c.enabled and (short_name is None or c.short_name == short_name):
            cam = c; break
    if cam is None:
        print(f"No enabled camera{' named ' + short_name if short_name else ''}.")
        return 1

    # Print connection state changes so you can see it come up.
    def hook(buf, old, new, reason):
        print(f"    [{time.strftime('%H:%M:%S')}] {old.value} -> {new.value}  ({reason})")

    buf = CameraBuffer(cam, cfg.buffer_seconds, cfg.replay_seconds,
                       on_state_change=hook)

    print(f"Grab test — {cam.short_name} ({cam.long_name})")
    print(f"  target clip length: {length:.0f}s   gap between grabs: {gap:.0f}s")
    print(f"  source: {cam.rtsp_url_safe}\n")
    buf.start()

    # Wait for the buffer to hold at least `length` seconds.
    print(f"Filling buffer to {length:.0f}s ...")
    deadline = time.monotonic() + length + 25
    while time.monotonic() < deadline:
        have = buf.seconds_buffered
        print(f"\r  buffered: {have:4.1f}s   state: {buf.status()['state']}   ",
              end="", flush=True)
        if have >= length:
            break
        time.sleep(1.0)
    print()

    if buf.seconds_buffered < length:
        print(f"\nBuffer never reached {length:.0f}s (state={buf.status()['state']}).")
        print("Check: camera reachable on the subnet, RTSP URL valid (try it in VLC).")
        buf.stop()
        return 2

    # Grab #1
    g1 = Path("grab1.mov")
    s1, e1 = buf.grab(g1, replay_seconds=length)
    print(f"\nGrab #1  ->  covers source {s1:.1f}s..{e1:.1f}s")
    print(describe(g1))

    # Let the buffer roll.
    print(f"\nLetting the buffer roll for {gap:.0f}s ...")
    time.sleep(gap)

    # Grab #2
    g2 = Path("grab2.mov")
    s2, e2 = buf.grab(g2, replay_seconds=length)
    print(f"\nGrab #2  ->  covers source {s2:.1f}s..{e2:.1f}s")
    print(describe(g2))

    buf.stop()

    advanced = s2 - s1
    print(f"\nBuffer rolled: grab #2 starts {advanced:.1f}s after grab #1 "
          f"(expected ~{gap:.0f}s).")
    print("Now PLAY grab1.mov and grab2.mov — they should show different moments.")
    return 0 if advanced > gap * 0.5 else 3


if __name__ == "__main__":
    raise SystemExit(main())
