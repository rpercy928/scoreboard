# pyav_buffer.py
#
# Pickleball Eye — in-memory replay buffer.
#
# Sub-steps 2a -> 2e. Current stage: STEP 2e (final).
#   2a  load + show config                              (done)
#   2b  connect + decode one frame                      (proven in 2c)
#   2c  fill once + remux a clean clip                  (done, verified on camera)
#   2d  continuous rolling buffer + grab on demand      (done, verified on camera)
# > 2e  watchdog + reconnect + reachable state machine  (this file)
#
# What 2e adds on top of 2d:
#   - The buffer thread now SUPERVISES itself. It runs forever: open -> stream ->
#     on any drop or stall, back off (jittered) and reopen. One camera failing
#     never touches the others.
#   - Two detectors decide "the stream is bad" (see the plan's 2e section):
#       * hard  : demux() raises (read timeout, socket error) -> caught broadly
#                 as av.FFmpegError (a timeout can surface as InvalidDataError).
#       * soft  : too long since the last usable packet landed (age > limit).
#   - A per-camera state machine, UP -> RECONNECTING -> DOWN, that is REACHABLE:
#     status() / a manager's status_all() expose it for the kiosk screen and the
#     notification layer. 2e produces the state; alerts consume it (out of 2e).
#   - Every transition fires on_state_change(), which by default writes one line
#     to a rotating log. Steady state logs NOTHING — only edges and errors.
#
# Tuning (initial values per the dev plan):
#     OPEN_TIMEOUT = 8   READ_TIMEOUT = 8   PACKET_AGE_LIMIT = 10
#     DOWN_AFTER = 150 (2.5 min)  -> confirmed-down gate
#
# Thresholds are constructor-overridable so tests can drive the machine fast.
#
import io
import logging
import random
import re
import sys
import threading
import time
from collections import deque
from enum import Enum
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Deque, List, Optional, Tuple

import av

from camera_config import load_cameras, CameraConfigError, Camera, CameraSet

# Mask the password in any rtsp://user:pass@host string before it reaches a log
# or status field — the transition log is persistent and must not carry secrets.
_RTSP_CRED = re.compile(r"(rtsp://[^:/@\s]+:)[^@\s]*(@)")


def _mask(s: str) -> str:
    return _RTSP_CRED.sub(r"\1***\2", s)

# --- network / timing defaults ---------------------------------------------
OPEN_TIMEOUT = 8.0        # secs: connect/handshake may block this long
READ_TIMEOUT = 8.0        # secs: a single blocking read may hang this long
PACKET_AGE_LIMIT = 10.0   # secs: no usable packet for this long -> soft stall
DOWN_AFTER = 150.0        # secs unreachable + reconnect failing -> CONFIRMED DOWN
BACKOFF_SCHEDULE = [0.0, 1.0, 2.0, 5.0, 10.0, 30.0]  # capped at last, forever
STARTUP_JITTER_MAX = 2.0  # secs: random start delay so 72 opens don't storm
RTSP_OPTIONS = {"rtsp_transport": "tcp"}

# Per-request replay length. A client may ask for any length in this range; the
# replay endpoint (step 4) validates it. The buffer retains replay_seconds+10s,
# so with the default 30s config (40s retained) any request up to ~35s has
# keyframe headroom; longer requests are served as "what we have".
REPLAY_SECONDS_MIN = 10
REPLAY_SECONDS_MAX = 35


class CamState(Enum):
    UP = "up"
    RECONNECTING = "reconnecting"
    DOWN = "down"


# ---------------------------------------------------------------------------
# The one pure decision: given the facts, what state should we be in?
# No I/O, no clock, no threads — trivially unit-testable (Method 1).
# ---------------------------------------------------------------------------
def next_state(streaming_fresh: bool, seconds_since_good: float,
               down_after: float) -> CamState:
    """streaming_fresh: we have an open stream AND a recent usable packet.
    seconds_since_good: wall-clock secs since the last usable packet landed."""
    if streaming_fresh:
        return CamState.UP
    if seconds_since_good >= down_after:
        return CamState.DOWN
    return CamState.RECONNECTING


def backoff_delay(attempt: int, rng: random.Random,
                  schedule: List[float] = BACKOFF_SCHEDULE) -> float:
    """Jittered backoff. attempt 1 -> ~1s, 2 -> ~2s, ... capped at ~30s.
    The 0.5-1.5x jitter decorrelates a mass reconnect so 72 cameras don't
    retry in lockstep."""
    base = schedule[min(attempt, len(schedule) - 1)]
    return base * rng.uniform(0.5, 1.5)


# ---------------------------------------------------------------------------
# Transition logging (rotating; steady state writes nothing)
# ---------------------------------------------------------------------------
_log = logging.getLogger("pbeye.state")


def configure_transition_log(path: str = "pbeye_state.log",
                             max_bytes: int = 2_000_000,
                             backups: int = 5,
                             echo_console: bool = False) -> None:
    _log.setLevel(logging.INFO)
    _log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups)
    fh.setFormatter(fmt)
    _log.addHandler(fh)
    if echo_console:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        _log.addHandler(sh)


def log_state_change(buf: "CameraBuffer", old: CamState, new: CamState,
                     reason: str) -> None:
    s = buf.status()
    _log.info("%-6s %-12s -> %-12s age=%5.1fs attempt=%d  %s",
              s["short_name"], old.value, new.value, s["age"],
              s["reconnects"], reason)


# ---------------------------------------------------------------------------
# RTSP packet source (the default; tests inject their own)
# ---------------------------------------------------------------------------
class _RtspSource:
    def __init__(self, buf: "CameraBuffer"):
        self.container = av.open(
            buf.cam.rtsp_url, options=RTSP_OPTIONS,
            timeout=(buf.open_timeout, buf.read_timeout),
        )
        vs = self.container.streams.video
        if not vs:
            self.container.close()
            raise av.FFmpegError(1, "no video track")
        self.stream = vs[0]
        with buf._lock:
            buf._template = self.stream
            buf._tb = self.stream.time_base

    def packets(self):
        return self.container.demux(self.stream)

    def close(self):
        try:
            self.container.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# The supervised rolling buffer
# ---------------------------------------------------------------------------
class CameraBuffer:
    def __init__(self, cam: Camera, buffer_seconds: float, replay_seconds: float,
                 on_state_change: Optional[Callable] = None,
                 now_fn: Callable[[], float] = time.monotonic,
                 source_factory: Optional[Callable] = None,
                 # overridable thresholds (tests pass tiny values):
                 open_timeout: float = OPEN_TIMEOUT,
                 read_timeout: float = READ_TIMEOUT,
                 age_limit: float = PACKET_AGE_LIMIT,
                 down_after: float = DOWN_AFTER,
                 backoff_schedule: List[float] = BACKOFF_SCHEDULE,
                 startup_jitter_max: float = STARTUP_JITTER_MAX,
                 rng: Optional[random.Random] = None):
        self.cam = cam
        self.buffer_seconds = float(buffer_seconds)
        self.replay_seconds = float(replay_seconds)

        self.open_timeout = open_timeout
        self.read_timeout = read_timeout
        self.age_limit = age_limit
        self.down_after = down_after
        self.backoff_schedule = backoff_schedule
        self.startup_jitter_max = startup_jitter_max

        self._on_state_change = on_state_change or log_state_change
        self._now = now_fn
        self._source_factory = source_factory or (lambda: _RtspSource(self))
        self._rng = rng or random.Random()

        self._packets: Deque[Tuple[float, av.Packet]] = deque()
        self._lock = threading.Lock()
        self._template = None
        self._tb = None

        self._state = CamState.RECONNECTING   # not up until packets flow
        self._state_since = self._now()
        self._last_good = self._now()
        self._last_error = ""
        self._reconnects = 0

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"buf-{self.cam.short_name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.read_timeout + 2)

    def _run(self) -> None:
        # Staggered start: avoid 72 simultaneous av.open() at boot.
        self._interruptible_sleep(self._rng.uniform(0, self.startup_jitter_max))
        self._last_good = self._now()
        attempt = 0
        while not self._stop.is_set():
            got_data = self._stream_once()
            if self._stop.is_set():
                break
            if got_data:
                attempt = 0            # a working stream resets the backoff
            self._evaluate(streaming_fresh=False)   # RECONNECTING or DOWN
            attempt += 1
            self._reconnects += 1
            self._interruptible_sleep(backoff_delay(attempt, self._rng,
                                                    self.backoff_schedule))

    # -- one connection attempt -------------------------------------------
    def _stream_once(self) -> bool:
        """Open, stream packets until it drops or stalls. Returns True if any
        usable data flowed this attempt."""
        got = False
        try:
            source = self._source_factory()
        except (av.FFmpegError, OSError) as e:
            self._last_error = _mask(f"open failed: {e}")
            return got

        # Session-local clock for the soft-stall gap. Reset at each open so the
        # first packet of a fresh connection is timed from the open, not from
        # the last packet before the disconnect (which would look stale and
        # spiral straight back into a stall).
        session_prev = self._now()
        try:
            for packet in source.packets():
                if self._stop.is_set():
                    return got
                if packet.size == 0:                # flush/empty packet, no data
                    continue
                now = self._now()
                gap = now - session_prev
                if gap > self.age_limit:            # SOFT stall (within session)
                    self._last_error = f"stall: {gap:.1f}s since last packet"
                    return got
                session_prev = now
                self._append_packet(packet)
                self._last_good = now               # fresh data resets outage clock
                self._last_error = ""               # healthy: recovery logs as "ok"
                got = True
                self._evaluate(streaming_fresh=True)   # -> UP
            self._last_error = "stream ended"          # demux generator ended
        except (av.FFmpegError, OSError) as e:          # HARD drop
            self._last_error = _mask(f"stream error: {e}")
        finally:
            source.close()
        return got

    # -- state -------------------------------------------------------------
    def _evaluate(self, streaming_fresh: bool) -> None:
        secs = 0.0 if streaming_fresh else (self._now() - self._last_good)
        self._transition(next_state(streaming_fresh, secs, self.down_after))

    def _transition(self, new: CamState) -> None:
        if new == self._state:
            return
        old = self._state
        self._state = new
        self._state_since = self._now()
        try:
            self._on_state_change(self, old, new, self._last_error or "ok")
        except Exception:
            pass

    def status(self) -> dict:
        with self._lock:
            state = self._state
            age = self._now() - self._last_good
            return {
                "short_name": self.cam.short_name,
                "long_name": self.cam.long_name,
                "court": self.cam.court,
                "state": state.value,
                "age": age,
                "reconnects": self._reconnects,
                "in_state": self._now() - self._state_since,
                "error": self._last_error,
            }

    # -- ingest ------------------------------------------------------------
    def _append_packet(self, packet: av.Packet) -> None:
        # Index by PC arrival time, not the camera's pts. Some cameras (VIKYLIN)
        # send pts that repeat, step backward, or jump; trimming and keyframe
        # selection must not depend on them. Clip timestamps are rebuilt in
        # _write_clip.
        t = self._now()
        with self._lock:
            self._packets.append((t, packet))
            while len(self._packets) > 1 and (
                self._packets[-1][0] - self._packets[0][0]) > self.buffer_seconds:
                self._packets.popleft()

    @property
    def seconds_buffered(self) -> float:
        with self._lock:
            if len(self._packets) < 2:
                return 0.0
            return self._packets[-1][0] - self._packets[0][0]

    # -- grab (unchanged from 2d: non-destructive) -------------------------
    def _write_clip(self, output_container, replay_seconds: Optional[float]
                    ) -> Tuple[float, float]:
        """Shared remux: pick the newest replay_seconds (keyframe-aligned,
        serve-what-you-have if thin), rebase timestamps, and mux into an already
        opened output container. Returns the (start, end) source window served.

        `replay_seconds` overrides the configured length per call — the replay
        endpoint passes the client's requested length (expected range
        REPLAY_SECONDS_MIN..MAX, 10-35 s; the endpoint enforces the range, this
        only bounds it to what the buffer can physically hold). If the buffer
        holds less than requested, the clip starts at the earliest keyframe —
        a shorter clip, never an error.
        """
        want = self.replay_seconds if replay_seconds is None else float(replay_seconds)
        want = max(1.0, min(want, self.buffer_seconds))   # bound to buffer capacity
        with self._lock:
            snapshot = list(self._packets)
            template = self._template
            tb = self._tb
        if not snapshot or template is None:
            raise RuntimeError("grab: buffer not ready.")

        end_t = snapshot[-1][0]
        target_start = end_t - want
        start_idx = None
        for i, (t, p) in enumerate(snapshot):
            if p.is_keyframe and t <= target_start:
                start_idx = i
        if start_idx is None:
            # Window reaches back past our oldest keyframe -> serve what we have.
            for i, (t, p) in enumerate(snapshot):
                if p.is_keyframe:
                    start_idx = i
                    break
        if start_idx is None:
            raise RuntimeError("grab: no keyframe in buffer.")

        clip = snapshot[start_idx:]
        out_stream = output_container.add_stream_from_template(template)

        # Rebuild timestamps instead of trusting the camera's. Use the camera's
        # own frame-to-frame step when it is sane (keeps smooth timing on good
        # cameras); otherwise substitute one nominal frame. DTS is strictly
        # increasing and PTS is never earlier than DTS, which is what the muxer
        # requires (violations raise ArgumentError 22).
        rate = template.average_rate or template.guessed_rate or 30
        try:
            frame_ticks = max(1, int(round(1.0 / (float(rate) * float(tb)))))
        except (ZeroDivisionError, TypeError, ValueError):
            frame_ticks = max(1, int(round(1.0 / (30.0 * float(tb)))))
        max_step = frame_ticks * 10            # beyond ~10 frames = a jump
        last_dts = -frame_ticks                # so the first packet lands at 0
        offset: Optional[int] = None           # maps camera time -> clip time
        written = 0
        skipped = 0
        for _t, p in clip:
            src = p.dts if p.dts is not None else p.pts
            if src is not None and offset is None:
                offset = -int(src)
            cand = int(src) + offset if src is not None else None
            if cand is not None and last_dts < cand <= last_dts + max_step:
                dts_out = cand                 # camera time is sane: keep it
            else:
                dts_out = last_dts + frame_ticks   # repeat/backward/jump/missing
                if src is not None and cand > last_dts + max_step:
                    offset = dts_out - int(src)    # re-anchor after a forward jump
            last_dts = dts_out
            cts = 0                            # keep B-frame reorder offset if sane
            if p.pts is not None and p.dts is not None:
                c = int(p.pts) - int(p.dts)
                if 0 <= c <= max_step:
                    cts = c
            np_ = av.Packet(bytes(p))          # rebuild so the buffer isn't mutated
            np_.dts = dts_out
            np_.pts = dts_out + cts
            np_.time_base = tb
            np_.is_keyframe = bool(p.is_keyframe)
            np_.stream = out_stream
            try:
                output_container.mux(np_)
                written += 1
            except av.FFmpegError:
                skipped += 1                   # one bad packet must not kill the clip
        if written == 0:
            raise RuntimeError("grab: no packets could be written.")
        if skipped:
            _log.info("%-6s clip: skipped %d of %d packets", self.cam.short_name,
                      skipped, len(clip))
        return (clip[0][0], clip[-1][0])

    def grab(self, out_path: Path,
             replay_seconds: Optional[float] = None) -> Tuple[float, float]:
        """Write the newest replay_seconds to out_path as .mov (QuickTime brand,
        H.264 stream-copy, faststart, no audio). Returns the served window."""
        out = av.open(str(out_path), mode="w", format="mov",
                      options={"movflags": "faststart"})
        try:
            return self._write_clip(out, replay_seconds)
        finally:
            out.close()

    def grab_bytes(self, replay_seconds: Optional[float] = None
                   ) -> Tuple[bytes, float, float]:
        """Same clip as grab(), remuxed to an in-memory .mov — no temp file.
        Returns (mov_bytes, start, end). This is what the replay endpoint uses
        so it can stream the clip straight out without touching disk.

        Note: no faststart here. ffmpeg's faststart relocates the moov atom via
        a temp file when the output isn't a real seekable file, which fails for
        an in-memory buffer. It doesn't matter: the endpoint returns the whole
        clip in one response, so the client has the complete file and moov
        position affects neither playback nor seeking. faststart is kept on the
        file-writing path (grab) where it works. The QuickTime brand is retained
        either way (format='mov')."""
        buf = io.BytesIO()
        out = av.open(buf, mode="w", format="mov")
        try:
            start, end = self._write_clip(out, replay_seconds)
        finally:
            out.close()
        return buf.getvalue(), start, end

    @property
    def is_ready(self) -> bool:
        """True when a clip can be produced right now (template known + packets
        buffered). The endpoint uses this to return 503 before attempting a grab."""
        with self._lock:
            return self._template is not None and len(self._packets) > 0

    # -- helpers -----------------------------------------------------------
    def _interruptible_sleep(self, seconds: float) -> None:
        # Wakes early if stop() is called, so shutdown isn't blocked by backoff.
        self._stop.wait(timeout=max(0.0, seconds))


# ---------------------------------------------------------------------------
# Manager: owns all cameras, exposes status_all() for kiosk + notify
# ---------------------------------------------------------------------------
class CameraBufferManager:
    def __init__(self, cfg: CameraSet, on_state_change: Optional[Callable] = None,
                 **buf_kwargs):
        self.buffers: List[CameraBuffer] = [
            CameraBuffer(c, cfg.buffer_seconds, cfg.replay_seconds,
                         on_state_change=on_state_change, **buf_kwargs)
            for c in cfg.cameras if c.enabled
        ]

    def start_all(self) -> None:
        for b in self.buffers:
            b.start()

    def stop_all(self) -> None:
        for b in self.buffers:
            b.stop()

    def status_all(self) -> List[dict]:
        return [b.status() for b in self.buffers]

    def get(self, short_name: str) -> Optional[CameraBuffer]:
        for b in self.buffers:
            if b.cam.short_name == short_name:
                return b
        return None


# ---------------------------------------------------------------------------
# main — run the supervised buffers and print a live status table.
# On the real PC: run this, unplug a camera's PoE, watch its state change here
# and in pbeye_state.log; replug and watch it recover. (Method 3.)
# ---------------------------------------------------------------------------
def main() -> int:
    # Optional test overrides so a real-camera cycle is quick to watch:
    #   python pyav_buffer.py --down-after 20 --age 10
    down_after = DOWN_AFTER
    age_limit = PACKET_AGE_LIMIT
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--down-after":
            i += 1; down_after = float(args[i])
        elif a == "--age":
            i += 1; age_limit = float(args[i])
        i += 1

    try:
        cfg = load_cameras()
    except CameraConfigError as e:
        print("Cannot start — problem with the camera configuration:\n")
        print(e)
        return 1

    configure_transition_log("pbeye_state.log")

    # Print each transition on its own clean line (above the live status line),
    # and also record it to the rotating log file.
    def hook(buf, old, new, reason):
        log_state_change(buf, old, new, reason)
        print(f"\n  * {buf.cam.short_name:6} {old.value:12} -> {new.value:12} "
              f"({reason})", flush=True)

    mgr = CameraBufferManager(cfg, on_state_change=hook,
                              down_after=down_after, age_limit=age_limit)

    print(f"Step 2e — supervising {len(mgr.buffers)} camera(s). Ctrl-C to stop.")
    print(f"  open/read timeout {OPEN_TIMEOUT:.0f}/{READ_TIMEOUT:.0f}s   "
          f"stall age {age_limit:.0f}s   down after {down_after:.0f}s")
    print(f"  transitions -> pbeye_state.log\n")
    mgr.start_all()

    try:
        while True:
            time.sleep(1.0)
            row = "   ".join(
                f"{s['short_name']}:{s['state']}({s['age']:.0f}s)"
                for s in mgr.status_all())
            print("\r  " + row + "        ", end="", flush=True)
    except KeyboardInterrupt:
        print("\nstopping...")
        mgr.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
