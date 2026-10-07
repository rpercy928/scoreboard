# camera_config.py
#
# Loads and validates cameraConfig.json + camera.env.
#
# The goal here is that when you make a mistake in the JSON, you get a clear,
# plain-English message telling you exactly what's wrong and in which camera —
# instead of a confusing Python traceback.
#
# Usage from your app:
#
#     from camera_config import load_cameras
#     cameras = load_cameras()          # raises CameraConfigError with a friendly message on any problem
#     for cam in cameras:
#         print(cam.short_name, cam.rtsp_url)
#
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

# Optional: load camera.env if python-dotenv is installed. If it isn't, we fall
# back to reading the file ourselves so this still works.
CONFIG_PATH = Path(os.getenv("CAMERA_CONFIG_PATH", "camerasConfig.json"))
ENV_PATH = Path(os.getenv("CAMERA_ENV_PATH", "cameraAccess.env"))

# Buffer headroom: we always keep this many extra seconds beyond the largest
# requested clip so there's a keyframe before the requested window and clips
# start clean. This is the DEFAULT; the JSON may override it with the top-level
# "buffer_headroom_seconds".
BUFFER_HEADROOM_SEC = 10


class CameraConfigError(Exception):
    """Raised when the config or env file has a problem. The message is meant
    to be shown directly to the person editing the files."""
    pass


@dataclass
class CameraSet:
    """Everything the app needs after loading config: the list of cameras plus
    the timing globals. replay_seconds is the GLOBAL RR length you set in the
    JSON; headroom_seconds is the global keyframe headroom. Each camera's own
    buffer_seconds is DERIVED (max of its RR and HC lengths, plus headroom) and
    is how many seconds that camera keeps in memory. buffer_seconds on the set
    is the LARGEST camera buffer (what the buffer manager must be able to hold)."""
    cameras: "List[Camera]"
    replay_seconds: int
    buffer_seconds: int          # = max camera buffer (the ceiling across all cameras)
    headroom_seconds: int = BUFFER_HEADROOM_SEC

    def __iter__(self):
        # Lets you still write `for cam in load_cameras():` if you want.
        return iter(self.cameras)

    def __len__(self):
        return len(self.cameras)

    def highlight_cameras(self, court: Optional[str] = None) -> "List[Camera]":
        """Cameras that contribute a clip on a Highlight Clip press. Optionally
        filtered to one court. Enabled cameras only."""
        out = [c for c in self.cameras if c.enabled and c.include_in_highlight]
        if court is not None:
            out = [c for c in out if c.court == court]
        return out


@dataclass
class Camera:
    short_name: str
    long_name: str
    court: str
    ip: str
    rtsp_port: int
    rtsp_path: str
    enabled: bool
    username: str
    password: str
    # Highlight Clip + timing (all derived/resolved at load time):
    include_in_highlight: bool = False  # does this camera contribute a clip on an HC press
    replay_seconds: int = 0             # resolved RR length (own override or global)
    highlight_seconds: int = 0          # resolved HC length (0 if not in highlight)
    buffer_seconds: int = 0             # DERIVED: max(replay, highlight) + headroom
    # Court-relative position read from the short name (B1, B2, SA, SA1, SA2,
    # SB, SB1, SB2, OH). Old compass names are translated (C1BN -> B1). The
    # short name itself is never changed; it stays the key for /replay, logs
    # and clip file names. The iPad uses position to place the camera button.
    position: str = ""

    @property
    def rtsp_url(self) -> str:
        # e.g. rtsp://admin:pass@192.168.8.101:554/Streaming/Channels/101
        path = self.rtsp_path if self.rtsp_path.startswith("/") else "/" + self.rtsp_path
        return f"rtsp://{self.username}:{self.password}@{self.ip}:{self.rtsp_port}{path}"

    @property
    def rtsp_url_safe(self) -> str:
        # Same URL but with the password hidden, safe for logging.
        path = self.rtsp_path if self.rtsp_path.startswith("/") else "/" + self.rtsp_path
        return f"rtsp://{self.username}:***@{self.ip}:{self.rtsp_port}{path}"


# ---------------------------------------------------------------------------
# Loading the shared credentials from camera.env
# ---------------------------------------------------------------------------
def _load_env() -> tuple[str, str]:
    user = os.getenv("CAMERA_USER")
    password = os.getenv("CAMERA_PASS")

    # If not already in the environment, read camera.env directly.
    if (not user or not password) and ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if key == "CAMERA_USER" and not user:
                user = val
            elif key == "CAMERA_PASS" and not password:
                password = val

    if not user or not password:
        if not ENV_PATH.exists():
            raise CameraConfigError(
                f"Camera credentials file '{ENV_PATH}' does not exist.\n"
                f"  This file is deliberately not in source control, so a fresh\n"
                f"  clone will not have it. Create it next to camerasConfig.json:\n"
                f"      CAMERA_USER=your_camera_login\n"
                f"      CAMERA_PASS=your_camera_password\n"
                f"  See Install_Instructions.txt."
            )
        raise CameraConfigError(
            f"'{ENV_PATH}' exists but CAMERA_USER and/or CAMERA_PASS is missing or blank.\n"
            f"  Fix: open it and set both to your camera's real login."
        )

    if "CHANGE_ME" in user or "CHANGE_ME" in password:
        raise CameraConfigError(
            f"The camera login in '{ENV_PATH}' still has the placeholder values.\n"
            f"  Fix: replace CHANGE_ME_username and CHANGE_ME_password with the real login."
        )

    return user, password


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
_IP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")

# short name convention: C + court number + position code. The position code
# starts with a letter and may end in a digit (C1B1, C1SA2, C3OH). Old compass
# codes still match (C1BN, C1EN).
_SHORT_NAME_RE = re.compile(r"^C(\d+)([A-Z][A-Z0-9]*)$")

# Court-relative position codes. Named clockwise seen from above:
# End 1, Side A, End 2, Side B (stand behind End 1 facing the court:
# Side A is on your left).
POSITION_CODES = ("B1", "B2", "SA", "SA1", "SA2", "SB", "SB1", "SB2", "OH")

# Accepted alternatives -> position code. Old compass names translate with
# End 1 = north and Side A = east (clockwise for a north-south court).
# Reversed letters are accepted only where they cannot be confused with
# another code (SB is always Side B, BS is always the old south baseline).
_POSITION_ALIASES = {
    # old compass names
    "BN": "B1", "BS": "B2",
    "EN": "SA1", "ES": "SA2", "WN": "SB1", "WS": "SB2",
    "E": "SA", "W": "SB",
    # reversed old names (unambiguous only)
    "NB": "B1", "NE": "SA1", "SE": "SA2", "NW": "SB1", "SW": "SB2",
    # reversed new names (unambiguous only)
    "AS": "SA", "AS1": "SA1", "AS2": "SA2", "BS1": "SB1", "BS2": "SB2",
    # overhead / kitchen camera
    "KB": "OH",
}


def _position_from_code(code: str) -> Optional[str]:
    """Position for the code part of a short name, or None if unknown."""
    if code in POSITION_CODES:
        return code
    return _POSITION_ALIASES.get(code)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise CameraConfigError(msg)


def _validate_ip(ip: str, where: str) -> None:
    _require(
        isinstance(ip, str) and bool(_IP_RE.match(ip)),
        f"{where}: 'ip' is '{ip}', which does not look like an IP address "
        f"(expected something like 192.168.8.101).",
    )
    for part in ip.split("."):
        _require(
            0 <= int(part) <= 255,
            f"{where}: 'ip' has a number out of range in '{ip}' "
            f"(each part must be 0-255).",
        )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def load_cameras() -> CameraSet:
    # 1. File exists?
    if not CONFIG_PATH.exists():
        raise CameraConfigError(
            f"Config file '{CONFIG_PATH}' was not found.\n"
            f"  Fix: make sure cameraConfig.json is in the folder you run the app from,\n"
            f"  or set CAMERA_CONFIG_PATH to its location."
        )

    # 2. Is it valid JSON? (catches missing commas, brackets, etc.)
    raw_text = CONFIG_PATH.read_text(encoding="utf-8")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as e:
        # json's error already includes line/column — surface it clearly.
        raise CameraConfigError(
            f"'{CONFIG_PATH}' is not valid JSON.\n"
            f"  Problem near line {e.lineno}, column {e.colno}: {e.msg}.\n"
            f"  Common causes: a missing comma between entries, a trailing comma\n"
            f"  after the last entry, or a missing quote or bracket."
        ) from None

    # 3. Top-level shape.
    _require(
        isinstance(data, dict),
        f"'{CONFIG_PATH}': the top level should be an object with a 'cameras' list.",
    )
    _require(
        "cameras" in data and isinstance(data["cameras"], list),
        f"'{CONFIG_PATH}': missing a 'cameras' list. Expected \"cameras\": [ ... ].",
    )
    _require(
        len(data["cameras"]) > 0,
        f"'{CONFIG_PATH}': the 'cameras' list is empty — add at least one camera.",
    )

    # replay_seconds is the one value you set. The amount we keep in memory
    # (buffer_seconds) is derived: replay_seconds + BUFFER_HEADROOM_SEC. This
    # means you only ever tune one number and the two can never disagree.
    replay_seconds = data.get("replay_seconds", 30)
    _require(
        isinstance(replay_seconds, (int, float)) and not isinstance(replay_seconds, bool),
        f"'{CONFIG_PATH}': 'replay_seconds' should be a number (got {replay_seconds!r}).",
    )
    _require(
        1 <= replay_seconds <= 120,
        f"'{CONFIG_PATH}': 'replay_seconds' should be between 1 and 120 (got {replay_seconds}).",
    )
    replay_seconds = int(replay_seconds)

    # Global keyframe headroom (was hardcoded +10; now optionally set in the JSON).
    headroom = data.get("buffer_headroom_seconds", BUFFER_HEADROOM_SEC)
    _require(
        isinstance(headroom, (int, float)) and not isinstance(headroom, bool),
        f"'{CONFIG_PATH}': 'buffer_headroom_seconds' should be a number (got {headroom!r}).",
    )
    _require(
        0 <= headroom <= 60,
        f"'{CONFIG_PATH}': 'buffer_headroom_seconds' should be between 0 and 60 (got {headroom}).",
    )
    headroom = int(headroom)

    username, password = _load_env()

    required_fields = ("short_name", "long_name", "court", "ip")
    # Every field the loader understands. Anything else (except _comment notes)
    # is likely a typo — we warn so a misspelled key isn't silently ignored.
    known_fields = {
        "short_name", "long_name", "court", "ip", "rtsp_port", "rtsp_path",
        "enabled", "include_in_highlight", "highlight_seconds", "replay_seconds",
    }
    seen_short_names = set()
    cameras: List[Camera] = []

    for i, entry in enumerate(data["cameras"]):
        where = f"camera #{i + 1}"
        _require(
            isinstance(entry, dict),
            f"{where}: each camera should be an object with fields like short_name, ip, etc.",
        )

        # Give a better "where" label once we know the short name.
        sn = entry.get("short_name")
        if isinstance(sn, str) and sn:
            where = f"camera '{sn}'"

        # Warn on unrecognized field names (likely typos). Notes starting with
        # "_" are intentional and ignored. This catches e.g. "include_in_highlite".
        for key in entry:
            if key.startswith("_") or key in known_fields:
                continue
            suggestion = ""
            # Cheap "did you mean": closest known field by shared-prefix length.
            best, best_score = None, 0
            for kf in known_fields:
                score = len(os.path.commonprefix([key.lower(), kf]))
                if score > best_score:
                    best, best_score = kf, score
            if best and best_score >= 3:
                suggestion = f" Did you mean '{best}'?"
            print(
                f"[camera_config] Note: {where} has an unrecognized field "
                f"'{key}' — it is ignored.{suggestion}"
            )

        # Required fields present and non-empty.
        for field in required_fields:
            _require(
                field in entry and isinstance(entry[field], str) and entry[field].strip(),
                f"{where}: missing or empty required field '{field}'.",
            )

        short_name = entry["short_name"].strip()

        # Short-name convention (spec hard rule: cannot begin with a number).
        _require(
            not short_name[0].isdigit(),
            f"{where}: short_name '{short_name}' cannot begin with a number "
            f"(Blue Iris rule — start it with a letter, e.g. C1B1).",
        )
        m = _SHORT_NAME_RE.match(short_name)
        if not m:
            # Warning-level convention issue, but we still raise so you catch typos early.
            raise CameraConfigError(
                f"{where}: short_name '{short_name}' does not match the naming convention "
                f"C + court number + position code (e.g. C1B1, C1SA2, C1OH).\n"
                f"  If this is intentional, tell me and we can relax this check."
            )
        position = _position_from_code(m.group(2))
        _require(
            position is not None,
            f"{where}: short_name '{short_name}' ends in '{m.group(2)}', which is not a "
            f"known position.\n"
            f"  Use one of: B1, B2 (baselines), SA or SA1/SA2 (Side A), "
            f"SB or SB1/SB2 (Side B), OH (overhead).\n"
            f"  Old compass names also work: BN, BS, EN, ES, WN, WS, E, W, KB.",
        )

        # Unique short names.
        _require(
            short_name not in seen_short_names,
            f"{where}: short_name '{short_name}' is used more than once. "
            f"Each camera needs a unique short name.",
        )
        seen_short_names.add(short_name)

        # IP.
        _validate_ip(entry["ip"].strip(), where)

        # Optional fields with sensible defaults.
        rtsp_port = entry.get("rtsp_port", 554)
        _require(
            isinstance(rtsp_port, int) and 1 <= rtsp_port <= 65535,
            f"{where}: 'rtsp_port' should be a whole number 1-65535 (got {rtsp_port!r}).",
        )

        rtsp_path = entry.get("rtsp_path", "/Streaming/Channels/101")
        _require(
            isinstance(rtsp_path, str) and rtsp_path.strip(),
            f"{where}: 'rtsp_path' should be a non-empty string "
            f"(e.g. /Streaming/Channels/101).",
        )

        enabled = entry.get("enabled", True)
        _require(
            isinstance(enabled, bool),
            f"{where}: 'enabled' should be true or false (got {enabled!r}).",
        )

        # --- Highlight Clip + timing (all optional, sensible defaults) ---
        include_in_highlight = entry.get("include_in_highlight", False)
        _require(
            isinstance(include_in_highlight, bool),
            f"{where}: 'include_in_highlight' should be true or false "
            f"(got {include_in_highlight!r}).",
        )

        # Optional per-camera RR override; else the global replay_seconds.
        cam_replay = entry.get("replay_seconds", replay_seconds)
        _require(
            isinstance(cam_replay, (int, float)) and not isinstance(cam_replay, bool),
            f"{where}: 'replay_seconds' should be a number (got {cam_replay!r}).",
        )
        _require(
            1 <= cam_replay <= 300,
            f"{where}: 'replay_seconds' should be between 1 and 300 (got {cam_replay}).",
        )
        cam_replay = int(cam_replay)

        # HC length: only meaningful if the camera is in the highlight set.
        # Default falls back to this camera's resolved RR length.
        if include_in_highlight:
            if "highlight_seconds" not in entry:
                print(
                    f"[camera_config] Note: {where} is in the highlight set but has "
                    f"no 'highlight_seconds' — using the replay length ({cam_replay}s)."
                )
            hc = entry.get("highlight_seconds", cam_replay)
            _require(
                isinstance(hc, (int, float)) and not isinstance(hc, bool),
                f"{where}: 'highlight_seconds' should be a number (got {hc!r}).",
            )
            _require(
                1 <= hc <= 600,
                f"{where}: 'highlight_seconds' should be between 1 and 600 (got {hc}). "
                f"(The overhead camera may want a long value like 120.)",
            )
            hc = int(hc)
        else:
            # If highlight_seconds is set but the camera isn't in HC, warn gently
            # via a note but don't fail — it simply has no effect.
            if "highlight_seconds" in entry:
                print(
                    f"[camera_config] Note: {where} has 'highlight_seconds' but "
                    f"'include_in_highlight' is false — the HC length is ignored."
                )
            hc = 0

        # DERIVED buffer for this camera: big enough for its largest clip + headroom.
        cam_buffer = max(cam_replay, hc) + headroom

        cameras.append(
            Camera(
                short_name=short_name,
                long_name=entry["long_name"].strip(),
                court=entry["court"].strip(),
                ip=entry["ip"].strip(),
                rtsp_port=rtsp_port,
                rtsp_path=rtsp_path.strip(),
                enabled=enabled,
                username=username,
                password=password,
                include_in_highlight=include_in_highlight,
                replay_seconds=cam_replay,
                highlight_seconds=hc,
                buffer_seconds=cam_buffer,
                position=position,
            )
        )

    # Warn (not fail) if the placeholder IP is still present — helps during setup.
    for cam in cameras:
        if cam.ip == "192.168.8.101":
            print(
                f"[camera_config] Note: camera '{cam.short_name}' still has the "
                f"placeholder IP 192.168.8.101 — update it once you know the real address."
            )

    # Each position may be used once per court, and a sideline has either one
    # camera (SA) or two halves (SA1/SA2), never both.
    by_court = {}
    for cam in cameras:
        by_court.setdefault(cam.court, []).append(cam)
    for court, cams in by_court.items():
        used = {}
        for cam in cams:
            _require(
                cam.position not in used,
                f"Court '{court}': cameras '{used.get(cam.position, '')}' and "
                f"'{cam.short_name}' are both position {cam.position}. "
                f"Each position can have only one camera per court.",
            )
            used[cam.position] = cam.short_name
        for side in ("SA", "SB"):
            halves = [p for p in (side + "1", side + "2") if p in used]
            _require(
                not (side in used and halves),
                f"Court '{court}': '{used.get(side, '')}' covers the whole {side} sideline, "
                f"but '{used.get(halves[0], '') if halves else ''}' covers half of it. "
                f"Use either one camera ({side}) or two halves ({side}1 and {side}2).",
            )

    # The set-level buffer_seconds is the LARGEST per-camera buffer — i.e. the
    # ceiling the buffer manager must be able to hold. With no HC cameras this
    # equals replay_seconds + headroom (exactly the old behavior).
    max_cam_buffer = max((c.buffer_seconds for c in cameras), default=replay_seconds + headroom)

    return CameraSet(
        cameras=cameras,
        replay_seconds=replay_seconds,
        buffer_seconds=int(max_cam_buffer),
        headroom_seconds=headroom,
    )


# Quick self-test: run `python camera_config.py` to check your files.
if __name__ == "__main__":
    try:
        cfg = load_cameras()
    except CameraConfigError as e:
        print("There is a problem with your camera configuration:\n")
        print(e)
        raise SystemExit(1)

    print(f"Config looks good. Loaded {len(cfg)} camera(s).")
    print(f"  Global RR length : {cfg.replay_seconds}s  (what a replay hands back)")
    print(f"  Headroom         : {cfg.headroom_seconds}s")
    print(f"  Max buffer       : {cfg.buffer_seconds}s  (largest camera buffer to hold in memory)\n")
    hc = cfg.highlight_cameras()
    print(f"  Highlight-Clip cameras: {', '.join(c.short_name for c in hc) or '(none)'}\n")
    for c in cfg.cameras:
        state = "enabled" if c.enabled else "disabled"
        inhc = "HC" if c.include_in_highlight else "  "
        hc_len = f"hc={c.highlight_seconds}s" if c.include_in_highlight else "hc=-"
        print(f"  [{inhc}] {c.short_name}  position={c.position}  ({c.long_name})  [{state}]")
        print(f"        rr={c.replay_seconds}s  {hc_len}  buffer={c.buffer_seconds}s")
        print(f"        {c.rtsp_url_safe}")
