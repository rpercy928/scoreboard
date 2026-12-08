from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Dict, Any, Optional, List
from pathlib import Path
import asyncio
import json
import time
from fastapi import UploadFile, File, Form
import os
import re
import socket
import uuid
import zipfile
import io
from fastapi.responses import JSONResponse
import segno
from zeroconf import ServiceInfo, InterfaceChoice
from zeroconf.asyncio import AsyncZeroconf

import mimetypes


mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("video/mp4", ".mp4")


# ---- Config (tweak as needed) ----
# Maximum time a Kitchen Bell image may remain active on the server unless the
# phone provides a smaller/larger maxLifecycleSeconds in metadata.
KITCHEN_MAX_LIFECYCLE_SECONDS_DEFAULT = int(os.environ.get("KITCHEN_MAX_LIFECYCLE_SECONDS", "120"))

# ---- Facility entitlement ----
# Reachability IS the proof of entitlement: a device that can call
# /api/entitlement is on the facility network. No login, no account.
# The grant is short-lived so it lapses on its own once the device leaves —
# the server cannot reach a phone in the parking lot to revoke anything.
FACILITY_NAME = os.environ.get("PBEYE_FACILITY_NAME", "Pickleball Eye Facility")
ENTITLEMENT_TTL_SECONDS = int(os.environ.get("PBEYE_ENTITLEMENT_TTL", "900"))
# ---- API token presence check ----
# Read here only to report on it. buffer_api and cameras_api do the real
# enforcement. Without it the server starts clean and the cameras wire, then
# every phone request 401s — a healthy-looking banner hiding a dead system.
# Deliberately does not raise: a missing token must not take down the
# scoreboard, same rule as a bad camera config.
_api_token = os.environ.get("PBE_API_TOKEN", "").strip()
_api_token_problem = None
if not _api_token:
    _api_token_problem = (
        "PBE_API_TOKEN is not set. The '.env' file is deliberately not in\n"
        "  source control, so a fresh clone will not have it. Create '.env'\n"
        "  next to app.py containing:\n"
        "      PBE_API_TOKEN=your_token_here\n"
        "  The same value must be in the iOS app. Until this is fixed the TV\n"
        "  pages work, but every phone request will be rejected with 401.\n"
        "  See Install_Instructions.txt."
    )
elif "CHANGE_ME" in _api_token:
    _api_token_problem = (
        "PBE_API_TOKEN in '.env' still has the placeholder value.\n"
        "  Fix: replace it with the real token, matching the iOS app."
    )
# ---- Bonjour / mDNS discovery ----
# Lets an unprovisioned phone on the facility WiFi find this server without
# anyone typing an address. Advertised on the same NIC _detect_local_ipv4()
# picks, so discovery and the QR always agree on which interface is "the"
# server address.
BONJOUR_SERVICE_TYPE = "_pbeye._tcp.local."
BONJOUR_INSTANCE_NAME = os.environ.get("PBEYE_BONJOUR_NAME", "PickleballEye")
BONJOUR_ENABLED = os.environ.get("PBEYE_BONJOUR", "1") != "0"


# Highlight Clip (Facility mode) deletion ceiling. 180 min = hard delete deadline,
# not a reminder. Facility policy lives here on the PC, mirroring the kitchen value.
HIGHLIGHT_MAX_LIFECYCLE_SECONDS_DEFAULT = int(os.environ.get("HIGHLIGHT_MAX_LIFECYCLE_SECONDS", "10800"))

app = FastAPI(title="Pickleball Eye Scoreboard Host")
app.mount("/static", StaticFiles(directory="static"), name="static")

# Usage log: every replay request, ping-pong upload, Highlight Clip press and
# highlight download -> logs/usage_log.csv, with tallies at /api/usage.
import usage_log
usage_log.install(app)

# --- Blue Iris /replay retired in step 5 -----------------------------------
# Superseded by the PyAV buffer endpoint below, which now owns GET /replay.
# bi_replay.py stays on disk as the deferred reliability option, no longer wired.
# from bi_replay import router as bi_replay_router
# app.include_router(bi_replay_router)

# --- PyAV replay buffer: last N seconds of each camera, served at /replay ----
# --- Camera names (court-scoped), served at /cameras -------------------------
from camera_config import load_cameras
from pyav_buffer import CameraBufferManager, configure_transition_log
from buffer_api import make_buffer_router, sweep_clips, CLIP_DIR
from cameras_api import make_cameras_router

_cam_cfg = None          # the loaded CameraSet, or None if the config is bad
_cam_cfg_error = None    # why it is bad, for the /cameras 503 message
buffer_manager = None

# Mock cameras (development and customer demos): PBE_MOCK_CAMERAS=1 in .env is
# the one switch. When on, the camera list comes from camerasConfig.mock.json,
# no camera login is needed, and replays come from video files in mock_clips
# (see mock_buffer.py). When off (0, blank or missing), everything is exactly as
# before: camerasConfig.json and cameraAccess.env. Off by default, so the venue
# PC never uses it by accident.
MOCK_CAMERAS = os.environ.get("PBE_MOCK_CAMERAS", "0").strip() == "1"

try:
    if MOCK_CAMERAS:
        import camera_config as _camera_config
        from mock_buffer import MOCK_CONFIG_PATH
        _camera_config.CONFIG_PATH = MOCK_CONFIG_PATH      # mock camera list
        os.environ.setdefault("CAMERA_USER", "mock")      # no camera is contacted,
        os.environ.setdefault("CAMERA_PASS", "mock")      # so no real login needed
    _cam_cfg = load_cameras()
    os.makedirs("logs", exist_ok=True)
    configure_transition_log("logs/pbeye_state.log")   # .bat sets cwd -> pinned path on PC
    if MOCK_CAMERAS:
        from mock_buffer import MockCameraBufferManager
        buffer_manager = MockCameraBufferManager(_cam_cfg)
        print("[startup] MOCK CAMERAS ON: replays come from mock_clips, not cameras")
    else:
        buffer_manager = CameraBufferManager(_cam_cfg)
    app.include_router(make_buffer_router(buffer_manager.get))  # PBE_API_TOKEN from .env
    print(f"[startup] replay buffer wired: {[b.cam.short_name for b in buffer_manager.buffers]}")
except Exception as e:
    # Never let a camera-config problem take down the scoreboard.
    _cam_cfg_error = str(e)
    print(f"[startup] replay buffer NOT wired: {e}")
    buffer_manager = None


def _camera_list():
    """Cameras for /cameras. Raises when the config never loaded; the router
    turns that into a 503 that names the problem."""
    if _cam_cfg is None:
        raise RuntimeError(_cam_cfg_error or "camera configuration not loaded")
    return _cam_cfg.cameras


def _highlight_cameras_for(court: str) -> "list":
    """Which cameras produce a clip on a Highlight Clip press for this court,
    each with its resolved HC length and derived buffer. This is the SELECTION
    the Facility capture path uses: one press -> one clip per camera returned
    here. Returns [] if config never loaded (so HC degrades gracefully)."""
    if _cam_cfg is None:
        return []
    return _cam_cfg.highlight_cameras(court)


@app.get("/api/{court}/highlight-cameras")
async def get_highlight_cameras(court: str):
    """Debug/inspection: the HC-flagged cameras for this court and their timing.
    Lets you verify the JSON selection without running a capture."""
    cams = _highlight_cameras_for(court)
    return {
        "court": court,
        "count": len(cams),
        "cameras": [
            {
                "short_name": c.short_name,
                "long_name": c.long_name,
                "highlight_seconds": c.highlight_seconds,
                "buffer_seconds": c.buffer_seconds,
            }
            for c in cams
        ],
    }


# Registered unconditionally, unlike /replay: with no cameras there is nothing
# to stream, but the phone still deserves an answer that explains itself. A bad
# config gives 503 "camera configuration unavailable: ..." instead of a 404 that
# is indistinguishable from a wrong URL. Must come before the /{court} catch-all
# route below, which it does by registration order.
app.include_router(make_cameras_router(_camera_list))       # PBE_API_TOKEN from .env
if _cam_cfg is not None:
    print(f"[startup] camera names wired: {[c.short_name for c in _cam_cfg.cameras]}")
else:
    print("[startup] camera names wired, but config is unloadable -> /cameras returns 503")

# --- Referee review requests (review_api.py), served at /api/review/... ------
# A replay station asks for a ruling on a saved clip (by clip ID); referee
# iPads claim and rule. Requests live in memory. Clips under review are pinned
# so the saved-clip cleanup never deletes them (see _sweep_saved_clips).
from review_api import ReviewStore, make_review_router

review_store = ReviewStore()


def _clip_exists(clip_id: str) -> bool:
    """True if the saved clip is on disk in buffer_api's clip folder."""
    return (bool(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", clip_id or ""))
            and (CLIP_DIR / f"{clip_id}.mov").is_file())


def _sweep_saved_clips() -> int:
    """Saved-clip cleanup: keep the newest PBE_CLIP_KEEP (default 200), and
    never delete a clip that has an open referee request."""
    return sweep_clips(keep=review_store.pinned_clip_ids())


app.include_router(make_review_router(review_store, _clip_exists))   # PBE_API_TOKEN from .env
print("[startup] referee review wired: /api/review/requests")
# ---------------------------------------------------------------------------

class ScoreUpdate(BaseModel):
    matchID: str
    courtID: str
    timestamp: str  # ISO-8601 string
    topScore: int
    bottomScore: int
    server: Optional[str] = None

score_state: Dict[str, Dict[str, Any]] = {}
court_queues: Dict[str, "asyncio.Queue[str]"] = {}

# --- Kitchen Bell state (per-court) ---
# Each record contains: imageID, fileName, captureTimestamp, receivedUnix,
# expiresUnix, staticURL.
kitchen_state: Dict[str, List[Dict[str, Any]]] = {}

# --- Replay MP4 state (per-court) ---
# The most recently uploaded replay for a court.
replay_state: Dict[str, Dict[str, Any]] = {}

# --- Highlight Clip state (Facility mode), per-court ---
# SEPARATE system from kitchen; kitchen is only a pattern being reused, never a dependency.
# Each record: shareId, fileName, filePath, staticURL, createdUnix, expiresUnix.
highlight_state: Dict[str, List[Dict[str, Any]]] = {}

# --- Server connection / QR state ---
SERVER_PORT = int(os.environ.get("PBEYE_PORT", "8080"))  # set to the port you run uvicorn on

_server_ip: str = "0.0.0.0"
# URL actually embedded in the QR when we have a usable IP
_server_url: str = ""
# Text shown under the QR (can be a URL or a friendly error)
_server_display_text: str = ""
_server_last_change_unix: float = 0.0  # 0 means "never changed since boot"


def _local_ipv4_candidates() -> list[str]:
    """Every IPv4 this host answers on, loopback excluded. Best effort."""
    found: list[str] = []
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        found.extend(addrs)
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in found:
                found.append(addr)
    except Exception:
        pass
    return [a for a in found if a and not a.startswith("127.")]


def _detect_local_ipv4() -> str:
    """
    The address venue devices should use to reach this server.

    Order:
      1. PBEYE_ADVERTISE_IP - exact address, wins outright
      2. PBEYE_LAN_PREFIX   - the local interface on the venue subnet
      3. route to internet  - prior behavior; correct only when the venue LAN
                              is also this PC's default route, which at a venue
                              with no WAN it is not
    """
    pinned = (os.environ.get("PBEYE_ADVERTISE_IP") or "").strip()
    if pinned:
        return pinned

    prefix = (os.environ.get("PBEYE_LAN_PREFIX") or "").strip()
    if prefix:
        candidates = _local_ipv4_candidates()
        for addr in candidates:
            if addr.startswith(prefix):
                return addr
        print(f"[startup] WARNING: no local address matches "
              f"PBEYE_LAN_PREFIX={prefix!r}; falling back to route detection. "
              f"Saw: {candidates}")

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass
    return ip

_azc: Optional[AsyncZeroconf] = None
_zc_info: Optional[ServiceInfo] = None


async def _bonjour_register(ip: str) -> None:
    """Advertise this server as _pbeye._tcp so phones can find it without
    provisioning. Never fatal: a discovery failure must not take down the
    scoreboard, it only means clients fall back to a provisioned URL.

    Async because the sync Zeroconf API deadlocks when called from inside a
    running event loop (raises EventLoopBlocked with an empty message)."""
    global _azc, _zc_info

    if not BONJOUR_ENABLED:
        print("[startup] bonjour disabled by PBEYE_BONJOUR=0")
        return

    if _is_unusable_ip(ip):
        print(f"[startup] bonjour NOT advertised: unusable IP {ip!r}")
        return

    try:
        await _bonjour_unregister()

        _zc_info = ServiceInfo(
            BONJOUR_SERVICE_TYPE,
            f"{BONJOUR_INSTANCE_NAME}.{BONJOUR_SERVICE_TYPE}",
            addresses=[socket.inet_aton(ip)],
            port=SERVER_PORT,
            properties={
                "facility": FACILITY_NAME,
                "path": "/api/entitlement",
                "ver": "1",
            },
            server=f"{BONJOUR_INSTANCE_NAME.lower()}.local.",
        )

        _azc = AsyncZeroconf(interfaces=InterfaceChoice.All)
        await _azc.async_register_service(_zc_info)
        print(f"[startup] bonjour advertised: {BONJOUR_INSTANCE_NAME} at {ip}:{SERVER_PORT}")
    except Exception as e:
        _azc = None
        _zc_info = None
        print(f"[startup] bonjour NOT advertised: {type(e).__name__}: {e}")


async def _bonjour_unregister() -> None:
    """Idempotent. Safe to call when nothing was ever registered."""
    global _azc, _zc_info
    try:
        if _azc is not None and _zc_info is not None:
            await _azc.async_unregister_service(_zc_info)
        if _azc is not None:
            await _azc.async_close()
    except Exception:
        pass
    finally:
        _azc = None
        _zc_info = None

def _build_base_url(ip: str) -> str:
    # iOS expects baseURL = http://IP:PORT and courtID = court1
    # so the “connect URL” should be http://IP:PORT/court1
    return f"http://{ip}:{SERVER_PORT}/court1"


def _is_apipa(ip: str) -> bool:
    # Windows APIPA when DHCP fails
    return bool(ip) and ip.startswith("169.254.")


def _is_unusable_ip(ip: str) -> bool:
    # Add more rules here if you ever want to hide other non-reachable cases
    return (
        (not ip)
        or _is_apipa(ip)
        or ip.startswith("127.")      # loopback
        or ip == "0.0.0.0"
    )


def _compute_connection_strings(ip: str) -> tuple[str, str]:
    """
    Returns (qr_url, display_text).
    - qr_url: what should be encoded in the QR (empty when unusable)
    - display_text: what should be shown under the QR (URL or friendly message)
    """
    if _is_unusable_ip(ip):
        return ("", "No IP address assigned by router")
    url = _build_base_url(ip)
    return (url, url)



@app.get("/{court}", response_class=HTMLResponse)
async def tv_page_alias(court: str):
    # Only alias court-style paths, so we don't accidentally shadow other endpoints.
    # (FastAPI will still match /api/... and /static/... first because they are more specific.)
    if not re.fullmatch(r"court\d+", court, flags=re.IGNORECASE):
        raise HTTPException(status_code=404, detail="Not Found")
    return HTMLResponse(build_tv_html(court))



def _make_qr_svg(url: str) -> str:
    """
    Returns raw SVG markup for the QR.
    Compatible with older/newer segno versions (some don't support compact= for SVG).
    """
    qr = segno.make(url)
    buf = io.BytesIO()

    try:
        # Newer segno versions may accept compact for SVG
        qr.save(buf, kind="svg", scale=6, border=2, compact=True)
    except TypeError:
        # Older segno: SVG writer doesn't accept compact
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=6, border=2)

    return buf.getvalue().decode("utf-8")



def get_queue(court: str) -> "asyncio.Queue[str]":
    if court not in court_queues:
        court_queues[court] = asyncio.Queue()
    return court_queues[court]

def set_score(court: str, payload: Dict[str, Any]) -> None:
    score_state[court] = payload
    msg = json.dumps({"type": "score", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)
    
# ---- Replay cleanup helpers ----
def clear_replay_video(court: str, reason: str) -> None:
    """
    Stops the active replay for this court:
      - deletes the MP4 file best-effort
      - clears replay_state[court]
      - emits replay_cleared via SSE
    Idempotent.
    """
    info = replay_state.pop(court, None)

    # Best-effort delete
    try:
        if info and info.get("filePath"):
            Path(info["filePath"]).unlink(missing_ok=True)
    except Exception:
        pass

    msg = json.dumps({"type": "replay_cleared", "court": court, "reason": reason})
    get_queue(court).put_nowait(msg)

    
# --- UI state (names + venue/tournament) ---
ui_state: Dict[str, Dict[str, Any]] = {}

class UIUpdate(BaseModel):
    topNames: Optional[List[str]] = None
    bottomNames: Optional[List[str]] = None
    venue: Optional[str] = None
    tournament: Optional[str] = None

def set_ui(court: str, payload: Dict[str, Any]) -> None:
    ui_state[court] = payload
    msg = json.dumps({"type": "ui", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)

@app.post("/api/{court}/ui")
async def post_ui(court: str, update: UIUpdate):
    set_ui(court, update.model_dump())
    return {"ok": True}

@app.get("/api/{court}/ui")
async def get_ui(court: str):
    return JSONResponse(
        ui_state.get(court) or {},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    )

    
    
# --- UI state (names + venue/tournament) and decal discovery ---
STATIC_DIR = Path("static")
DECALS_DIR = STATIC_DIR / "decals"

UPLOADS_DIR = STATIC_DIR / "uploads"
(UPLOADS_DIR).mkdir(parents=True, exist_ok=True)

def safe_name(name: str) -> str:
    # keep filenames simple and safe
    name = (name or "").strip()
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return name[:200] if name else "upload.bin"


# ---- Kitchen Bell helpers ----
def _parse_iso8601_sort_key(s: Optional[str]) -> str:
    """Best-effort sortable key for ISO-8601 timestamps.
    If missing/invalid, returns empty string so it sorts first."""
    if not s:
        return ""
    return str(s)


def _kitchen_sort_key(img: Dict[str, Any]):
    # Spec: oldest-first by captureTimestamp, tie-breaker: receivedTimestamp, then imageID.
    return (
        _parse_iso8601_sort_key(img.get("captureTimestamp")),
        float(img.get("receivedUnix", 0.0)),
        str(img.get("imageID", "")),
    )


def _prune_expired_kitchen_images(court: str, now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    items = kitchen_state.get(court) or []
    if not items:
        return 0

    kept: List[Dict[str, Any]] = []
    expired: List[Dict[str, Any]] = []
    for img in items:
        if now >= float(img.get("expiresUnix", 0.0)):
            expired.append(img)
        else:
            kept.append(img)

    if not expired:
        return 0

    # Delete expired files best-effort
    for img in expired:
        try:
            fp = img.get("filePath")
            if fp:
                Path(fp).unlink(missing_ok=True)
        except Exception:
            pass
        msg = json.dumps({"type": "kitchen_image_expired", "court": court, "imageID": img.get("imageID"), "reason": "lifecycle"})
        get_queue(court).put_nowait(msg)

    kitchen_state[court] = kept
    return len(expired)


def clear_kitchen_images(court: str, reason: str = "manual") -> None:
    items = kitchen_state.get(court) or []
    for img in items:
        try:
            fp = img.get("filePath")
            if fp:
                Path(fp).unlink(missing_ok=True)
        except Exception:
            pass

    kitchen_state[court] = []
    msg = json.dumps({"type": "kitchen_cleared", "court": court, "reason": reason})
    get_queue(court).put_nowait(msg)


# ---- Highlight Clip helpers (Facility mode) ----
# Built the same SHAPE as the kitchen helpers, but on their own highlight_state.
# Nothing here reads or writes kitchen state.

def _highlight_host_base() -> str:
    """Scheme+host+port for building QR/retrieval URLs. Uses detected LAN IP so an
    IP change does not brick retrieval; never hardcodes an address."""
    ip = _server_ip if (_server_ip and not _is_unusable_ip(_server_ip)) else _detect_local_ipv4()
    return f"http://{ip}:{SERVER_PORT}"


def highlight_count(court: str) -> int:
    """Measured, never maintained: the count IS len(live clips), computed fresh."""
    return len(highlight_state.get(court) or [])


def _emit_highlight_count(court: str, reason: str) -> None:
    msg = json.dumps({
        "type": "highlight_count_changed",
        "court": court,
        "count": highlight_count(court),
        "reason": reason,
    })
    get_queue(court).put_nowait(msg)


def _prune_expired_highlights(court: str, now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    items = highlight_state.get(court) or []
    if not items:
        return 0

    kept: List[Dict[str, Any]] = []
    expired: List[Dict[str, Any]] = []
    for clip in items:
        if now >= float(clip.get("expiresUnix", 0.0)):
            expired.append(clip)
        else:
            kept.append(clip)

    if not expired:
        return 0

    for clip in expired:
        try:
            fp = clip.get("filePath")
            if fp:
                Path(fp).unlink(missing_ok=True)
        except Exception:
            pass

    highlight_state[court] = kept
    _emit_highlight_count(court, reason="lifecycle")
    return len(expired)


def clear_highlights(court: str, reason: str = "manual") -> int:
    """Clear all: wipe the court's collection. Best-effort file delete."""
    items = highlight_state.get(court) or []
    n = len(items)
    for clip in items:
        try:
            fp = clip.get("filePath")
            if fp:
                Path(fp).unlink(missing_ok=True)
        except Exception:
            pass

    highlight_state[court] = []
    _emit_highlight_count(court, reason=reason)
    return n


# ---- Replay helpers ----
def set_replay(court: str, payload: Dict[str, Any]) -> None:
    replay_state[court] = payload
    msg = json.dumps({"type": "replay_video_added", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)

def update_replay_meta(court: str, clip_id: Optional[str], meta_patch: Dict[str, Any]) -> None:
    """
    Merge meta_patch into the currently active replay's payload["meta"] and broadcast
    replay_meta_updated to TV clients over SSE.
    """
    current = replay_state.get(court)
    if not current:
        return

    # Determine effective clip id
    effective_clip = clip_id or current.get("clipId")
    current_clip = current.get("clipId")

    # If a clip id was provided and doesn't match the active clip, ignore to avoid cross-clip updates
    if effective_clip and current_clip and effective_clip != current_clip:
        return

    # Merge patch into meta
    meta = current.get("meta") or {}
    meta.update(meta_patch)
    current["meta"] = meta

    msg = json.dumps({
        "type": "replay_meta_updated",
        "court": court,
        "payload": {
            "clipId": current_clip,
            "meta": meta_patch
        }
    })
    get_queue(court).put_nowait(msg)


# --- Decal sizing config (static/decals/decals.json) ---
DECALS_CONFIG_PATH = DECALS_DIR / "decals.json"
_decal_cfg_cache: Dict[str, Dict[str, str]] = {}
_decal_cfg_mtime: Optional[float] = None

def load_decal_config() -> Dict[str, Dict[str, str]]:
    """
    Reads static/decals/decals.json and returns a dict like:
      {"upperRight":{"maxH":"14vh","maxW":"24vw"}, ...}
    If file is missing or invalid, returns {}.
    Reloads automatically if file changes.
    """
    global _decal_cfg_cache, _decal_cfg_mtime
    try:
        st = DECALS_CONFIG_PATH.stat()
        mtime = st.st_mtime
    except FileNotFoundError:
        _decal_cfg_cache = {}
        _decal_cfg_mtime = None
        return {}

    if _decal_cfg_mtime is not None and mtime == _decal_cfg_mtime:
        return _decal_cfg_cache

    try:
        raw = json.loads(DECALS_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("decals.json must be a JSON object")

        out: Dict[str, Dict[str, str]] = {}
        for key in ("upperRight", "lowerRight", "center"):
            v = raw.get(key, {})
            if isinstance(v, dict):
                maxH = v.get("maxH")
                maxW = v.get("maxW")
                out[key] = {}
                if isinstance(maxH, str) and maxH.strip():
                    out[key]["maxH"] = maxH.strip()
                if isinstance(maxW, str) and maxW.strip():
                    out[key]["maxW"] = maxW.strip()

        _decal_cfg_cache = out
        _decal_cfg_mtime = mtime
        return out
    except Exception:
        # If JSON is malformed, ignore it and use defaults
        _decal_cfg_cache = {}
        _decal_cfg_mtime = mtime
        return {}


ui_state: Dict[str, Dict[str, Any]] = {}

class UIUpdate(BaseModel):
    topNames: Optional[List[str]] = None
    bottomNames: Optional[List[str]] = None
    venue: Optional[str] = None
    tournament: Optional[str] = None

def set_ui(court: str, payload: Dict[str, Any]) -> None:
    ui_state[court] = payload
    msg = json.dumps({"type": "ui", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)

def find_decal(prefix: str) -> Optional[str]:
    """
    Finds the first decal file in static/decals that starts with the given prefix,
    but in a tolerant way:
      - case-insensitive
      - ignores spaces, underscores, and hyphens
      - supports png/jpg/jpeg/webp
    Examples that all match prefix "upperRight":
      upperRight_logo.png
      UpperRight_logo.png
      upper right logo.png
      upper_right_logo.jpg
      upper-right-logo.webp
    Returns: "decals/<filename>" or None
    """
    if not DECALS_DIR.exists():
        return None

    def norm(s: str) -> str:
        return "".join(ch for ch in s.lower() if ch.isalnum())

    wanted = norm(prefix)
    exts = (".png", ".jpg", ".jpeg", ".webp")

    matches = []
    for p in DECALS_DIR.iterdir():
        if not p.is_file():
            continue
        # Skip macOS AppleDouble + hidden dotfiles
        if p.name.startswith("._") or p.name.startswith("."):
            continue
        if p.suffix.lower() not in exts:
            continue

        # Compare normalized filename (without extension) against normalized prefix
        name_no_ext = p.stem  # filename without extension
        if norm(name_no_ext).startswith(wanted):
            matches.append(p)

    if not matches:
        return None

    matches.sort(key=lambda x: x.name.lower())
    return f"decals/{matches[0].name}"

@app.post("/api/{court}/side")
async def post_side(court: str, payload: Dict[str, Any]):
    # Broadcast the side event (so TV can respond immediately).
    msg = json.dumps({"type": "side", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)

    # Treat sideout as score-impacting for display/cleanup (per your intent).
    clear_kitchen_images(court, reason="score_update")
    clear_replay_video(court, reason="score_update")

    return {"ok": True}
    
    
@app.get("/api/server-connection")
async def api_server_connection():
    """
    Returns current server IP/URL and last-change time.
    url == what is embedded in the QR (empty if unusable).
    displayText == what should be shown under the QR (URL or friendly message).
    """
    return JSONResponse({
        "ip": _server_ip,
        "url": _server_url,
        "displayText": _server_display_text,
        "lastChangeUnix": _server_last_change_unix,
        "port": SERVER_PORT,
    })

@app.get("/api/entitlement")
async def api_entitlement():
    """Facility-granted entitlement. Reachability IS the proof: if the device
    can call this, it is on the facility network. No login, no account."""
    now = time.time()
    return JSONResponse(
        {
            "entitled": True,
            "facility": FACILITY_NAME,
            "issuedUnix": now,
            "expiresUnix": now + ENTITLEMENT_TTL_SECONDS,
            "ttlSeconds": ENTITLEMENT_TTL_SECONDS,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )

@app.get("/api/server-qr.svg")
async def api_server_qr_svg():
    """
    QR encodes the same URL we show under it (when usable).
    If DHCP failed and we only have an APIPA address, encode a clear message instead.
    """
    try:
        ip = _server_ip or _detect_local_ipv4()
        qr_url, display = _compute_connection_strings(ip)

        # If we don't have a usable URL, encode a readable message.
        # (Scanning the QR will show this text on phones instead of a dead http://169.254...)
        payload = qr_url if qr_url else "No IP address assigned by router"

        svg = _make_qr_svg(payload)
        return Response(content=svg, media_type="image/svg+xml")
    except Exception as e:
        print(f"ERROR in /api/server-qr.svg: {e!r}")
        raise


@app.get("/api/p4d-qr.svg")
async def api_p4d_qr_svg():
    """
    P4D QR for troubleshooting: always encodes a known public URL.
    """
    svg = _make_qr_svg("https://pickleball4d.com")
    return Response(content=svg, media_type="image/svg+xml")    
    



@app.post("/api/{court}/score")
async def post_score(court: str, update: ScoreUpdate):
    if update.courtID != court:
        raise HTTPException(status_code=400, detail="courtID does not match URL court")

    set_score(court, update.model_dump())

    # Score update: clear kitchen immediately
    clear_kitchen_images(court, reason="score_update")

    # Score update: also end replay immediately (and delete MP4)
    clear_replay_video(court, reason="score_update")

    return {"ok": True}


@app.get("/api/{court}/score")
async def get_score(court: str):
    payload = score_state.get(court) or {
        "matchID": "none",
        "courtID": court,
        "timestamp": "",
        "topScore": 0,
        "bottomScore": 0,
        "server": None,
    }
    return JSONResponse(payload)
    
@app.post("/api/{court}/side")
async def post_side(court: str, payload: Dict[str, Any]):
    # Emit a "side" event so the TV can react immediately
    msg = json.dumps({"type": "side", "court": court, "payload": payload})
    get_queue(court).put_nowait(msg)

    # Treat side like a score-impacting event for media cleanup (per intent)
    clear_kitchen_images(court, reason="score_update")
    clear_replay_video(court, reason="score_update")

    return {"ok": True}

    
@app.get("/api/{court}/events")
async def sse_events(court: str):
    q = get_queue(court)

    async def event_stream():
        hello = json.dumps({"type": "hello", "court": court, "ts": time.time()})
        yield f"data: {hello}\n\n"
        while True:
            msg = await q.get()
            yield f"data: {msg}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")

@app.post("/api/{court}/kitchen-image")
async def upload_kitchen_image(
    court: str,
    metadata: str = Form(...),
    file: UploadFile = File(...)
):
    # Parse metadata JSON (the iPhone sends JSON bytes)
    try:
        meta = json.loads(metadata)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid metadata JSON: {e}")

    filename = safe_name(meta.get("fileName") or file.filename or "kitchen.jpg")

    out_dir = UPLOADS_DIR / court / "kitchen-image"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename

    data = await file.read()
    out_path.write_bytes(data)

    # Record lifecycle metadata (server-derived fields)
    received_unix = time.time()
    max_life = meta.get("maxLifecycleSeconds")
    try:
        max_life = int(max_life) if max_life is not None else KITCHEN_MAX_LIFECYCLE_SECONDS_DEFAULT
    except Exception:
        max_life = KITCHEN_MAX_LIFECYCLE_SECONDS_DEFAULT
    expires_unix = received_unix + float(max_life)

    static_url = f"/static/uploads/{court}/kitchen-image/{filename}"
    rec = {
        "imageID": meta.get("imageID") or Path(filename).stem,
        "captureTimestamp": meta.get("captureTimestamp"),
        "fileName": filename,
        "filePath": str(out_path),
        "receivedUnix": received_unix,
        "expiresUnix": expires_unix,
        "maxLifecycleSeconds": max_life,
        "staticURL": static_url,
    }

    kitchen_state.setdefault(court, []).append(rec)
    # Keep it sorted so the TV can just cycle in-order
    kitchen_state[court].sort(key=_kitchen_sort_key)

    msg = json.dumps({"type": "kitchen_image_added", "court": court, "payload": rec})
    get_queue(court).put_nowait(msg)

    return {
        "ok": True,
        "savedAs": str(out_path),
        "staticURL": static_url,
        "bytes": len(data),
        "meta": meta,
        "server": {
            "receivedUnix": received_unix,
            "expiresUnix": expires_unix,
            "effectiveMaxLifecycleSeconds": max_life,
        }
    }


@app.get("/api/{court}/kitchen-images")
async def get_kitchen_images(court: str):
    # Return only active (non-expired) images, oldest-first.
    _prune_expired_kitchen_images(court)
    items = (kitchen_state.get(court) or [])
    items = sorted(items, key=_kitchen_sort_key)
    return JSONResponse({"images": items})


@app.delete("/api/{court}/replay-video")
async def delete_replay_video(court: str):
    clear_replay_video(court, reason="manual")
    return {"ok": True}


@app.post("/api/{court}/replay-video")
async def upload_replay_video(
    court: str,
    metadata: str = Form(...),
    file: UploadFile = File(...)
):
    # If a replay is currently active, stop it + delete its MOV or MP4 immediately.
    # (Second file received rule)
    if court in replay_state:
        clear_replay_video(court, reason="replaced_by_new_upload")

    try:
        meta = json.loads(metadata)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid metadata JSON: {e}")

    filename = safe_name(meta.get("fileName") or file.filename or "")

    # Decide extension from filename OR content-type
    ext = Path(filename).suffix.lower()

    if not ext:
        ct = (file.content_type or "").lower()
        if ct == "video/quicktime":
            filename = (filename or "replay") + ".mov"
        elif ct == "video/mp4":
            filename = (filename or "replay") + ".mp4"
        else:
            # If nothing to infer from, default to mp4 (browser-friendlier)
            filename = (filename or "replay") + ".mp4"
        ext = Path(filename).suffix.lower()

    if ext not in (".mov", ".mp4"):
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported replay video extension '{ext}'. Expected .mov or .mp4"
        )

    # Optional: content-type sanity check (helps catch remembering wrong filename)
    ct = (file.content_type or "").lower()
    if ext == ".mov" and ct not in ("", "video/quicktime", "application/octet-stream"):
        raise HTTPException(status_code=415, detail=f"Unexpected Content-Type for .mov: {file.content_type}")
    if ext == ".mp4" and ct not in ("", "video/mp4", "application/octet-stream"):
        raise HTTPException(status_code=415, detail=f"Unexpected Content-Type for .mp4: {file.content_type}")


    out_dir = UPLOADS_DIR / court / "replay-video"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename

    data = await file.read()
    out_path.write_bytes(data)

    static_url = f"/static/uploads/{court}/replay-video/{filename}"
    payload = {
        "clipId": meta.get("clipId") or Path(filename).stem,
        "fileName": filename,
        "filePath": str(out_path),
        "receivedUnix": time.time(),
        "staticURL": static_url,
        "meta": meta,
    }
    set_replay(court, payload)

    return {
        "ok": True,
        "savedAs": str(out_path),
        "staticURL": static_url,
        "bytes": len(data),
        "meta": meta
    }



@app.get("/api/{court}/replay-video")
async def get_replay_video(court: str):
    return JSONResponse(replay_state.get(court) or {})


# =====================================================================
# Highlight Clip (Facility mode) endpoints
# Flow: store on each HC press -> per-court QR -> retrieval page -> clear.
# Local-WiFi retrieval only. Separate system from kitchen/replay.
# =====================================================================

def _store_highlight_bytes(court: str, data: bytes, ext: str = ".mov",
                           max_life: Optional[int] = None,
                           source_cam: Optional[str] = None) -> Dict[str, Any]:
    """Store one highlight clip (already-captured bytes) into the court's
    collection. Returns the record. Shared by the capture endpoint; mirrors the
    durability rules (opaque id, per-court/per-clip path, TTL stamp)."""
    share_id = uuid.uuid4().hex
    stored_name = f"{share_id}{ext}"
    out_dir = UPLOADS_DIR / court / "highlights"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / stored_name
    out_path.write_bytes(data)

    now = time.time()
    life = HIGHLIGHT_MAX_LIFECYCLE_SECONDS_DEFAULT if max_life is None else int(max_life)
    static_url = f"/static/uploads/{court}/highlights/{stored_name}"
    rec = {
        "shareId": share_id,
        "fileName": stored_name,
        "filePath": str(out_path),
        "staticURL": static_url,
        "createdUnix": now,
        "expiresUnix": now + float(life),
        "sourceCam": source_cam,
    }
    highlight_state.setdefault(court, []).append(rec)
    return rec


def _capture_court_clips(court: str):
    """Capture one clip PER HC-flagged camera for the court, pulled from that
    camera's live buffer at its configured highlight_seconds.

    Returns (clips, errors) where:
      clips  = [(short_name, mov_bytes), ...] for cameras that produced a clip
      errors = [(short_name, reason), ...]    for cameras that could not

    One camera not being ready never aborts the others: it is skipped and
    reported. Requires the buffer manager (real cameras) to be running."""
    clips = []
    errors = []
    cams = _highlight_cameras_for(court)
    if buffer_manager is None:
        for c in cams:
            errors.append((c.short_name, "no buffer manager (cameras not wired)"))
        return clips, errors

    for c in cams:
        buf = buffer_manager.get(c.short_name)
        if buf is None:
            errors.append((c.short_name, "no buffer for camera"))
            continue
        if not buf.is_ready:
            errors.append((c.short_name, "camera stream not ready"))
            continue
        try:
            # Highlights bypass the replay endpoint's 10-35s cap: grab_bytes only
            # bounds to the camera's own buffer, which is sized >= highlight_seconds.
            mov_bytes, _start, _end = buf.grab_bytes(replay_seconds=c.highlight_seconds)
            clips.append((c.short_name, mov_bytes))
        except RuntimeError as e:
            errors.append((c.short_name, str(e)))
    return clips, errors


@app.post("/api/{court}/highlight")
async def capture_highlight(court: str, request: Request):
    """HC press. Captures one clip from each HC-flagged camera's live buffer and
    either stores them (Facility) or returns them (Personal), per the delivery
    flag. This is the real production path — clips are camera views on the PC,
    not an upload from the device.

    Body (JSON, optional): {"delivery": "store" | "direct", "maxLifecycleSeconds": N}
      store  (default) = Facility: keep the clips for QR pickup; returns ids+count+url
      direct           = Personal: return the clip bytes for the device to save to Photos
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    delivery = (body.get("delivery") or "store").lower()
    max_life = body.get("maxLifecycleSeconds")

    clips, errors = _capture_court_clips(court)

    if not clips:
        # Nothing captured — tell the caller why (per camera), 503 = not ready.
        raise HTTPException(
            status_code=503,
            detail={"error": "no clips captured", "cameras": [
                {"cam": cam, "reason": reason} for cam, reason in errors]},
        )

    if delivery == "direct":
        # Personal: return the clips inline (base64) for the device to save.
        import base64
        return {
            "ok": True,
            "delivery": "direct",
            "clips": [
                {"sourceCam": cam, "bytes": len(b),
                 "mov_base64": base64.b64encode(b).decode("ascii")}
                for cam, b in clips
            ],
            "captured": len(clips),
            "skipped": [{"cam": cam, "reason": reason} for cam, reason in errors],
        }

    # Facility (store): file each clip into the court collection.
    stored = []
    for cam, b in clips:
        rec = _store_highlight_bytes(court, b, ext=".mov",
                                     max_life=max_life, source_cam=cam)
        stored.append({"shareId": rec["shareId"], "sourceCam": cam,
                       "bytes": len(b)})
    _emit_highlight_count(court, reason="added")

    return {
        "ok": True,
        "delivery": "store",
        "url": f"{_highlight_host_base()}/{court}/highlights",
        "count": highlight_count(court),
        "captured": len(stored),
        "clips": stored,
        "skipped": [{"cam": cam, "reason": reason} for cam, reason in errors],
    }


@app.get("/api/{court}/highlights")
async def get_highlights(court: str):
    """Live clips + count for the court (for the overlay/badge)."""
    _prune_expired_highlights(court)
    items = highlight_state.get(court) or []
    public = [
        {
            "shareId": c["shareId"],
            "staticURL": c["staticURL"],
            "createdUnix": c["createdUnix"],
            "expiresUnix": c["expiresUnix"],
        }
        for c in items
    ]
    return JSONResponse(
        {"count": len(public), "clips": public, "url": f"{_highlight_host_base()}/{court}/highlights"},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/api/{court}/highlights-qr.svg")
async def highlights_qr(court: str):
    """QR encoding the per-court retrieval page URL. Stable across presses."""
    url = f"{_highlight_host_base()}/{court}/highlights"
    svg = _make_qr_svg(url)
    return Response(content=svg, media_type="image/svg+xml")


@app.post("/api/{court}/highlights/clear")
async def clear_highlights_endpoint(court: str):
    """Clear all: wipe the court's collection."""
    n = clear_highlights(court, reason="manual")
    return {"ok": True, "cleared": n, "count": highlight_count(court)}


@app.get("/{court}/highlights", response_class=HTMLResponse)
async def highlights_page(court: str, request: Request):
    """Player-facing retrieval page (the QR target). Grab-and-go; delivery differs
    by platform (iOS zip + app nudge, Android sequential downloads). Local-WiFi only."""
    _prune_expired_highlights(court)
    items = highlight_state.get(court) or []
    platform = _detect_platform(request.headers.get("user-agent", ""))
    return HTMLResponse(build_highlights_html(court, items, platform=platform))


@app.get("/api/{court}/highlights.zip")
async def download_highlights_zip(court: str):
    """Bundle all live clips for the court into one zip for a single download."""
    _prune_expired_highlights(court)
    items = highlight_state.get(court) or []
    if not items:
        raise HTTPException(status_code=404, detail="No clips available for this court.")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for i, c in enumerate(items, start=1):
            fp = c.get("filePath")
            if not fp:
                continue
            p = Path(fp)
            if not p.exists():
                continue
            ext = p.suffix.lower() or ".mp4"
            zf.write(str(p), arcname=f"{court}_highlight_{i}{ext}")

    buf.seek(0)
    headers = {
        "Content-Disposition": f'attachment; filename="{court}_highlights.zip"',
        "Cache-Control": "no-store",
    }
    return Response(content=buf.getvalue(), media_type="application/zip", headers=headers)

@app.post("/api/{court}/replay-controls")
async def post_replay_controls(court: str, payload: Dict[str, Any]):
    """
    Metadata-only updates (speed/zoom) for the currently playing replay.
    Sends replay_meta_updated over SSE so the TV applies changes immediately.

    Expected (per spec):
      {
        "clipId": "...",
        "meta": {
          "playbackRate": 0.25,
          "zoom": { "scale": 3.0, "txNorm": -0.10, "tyNorm": -0.05 }
        }
      }

    We also accept convenience forms (to be tolerant):
      - playbackSpeed -> playbackRate
      - zoomScale -> zoom.scale
      - txNorm/tyNorm at top-level -> zoom.txNorm/zoom.tyNorm
    """
    current = replay_state.get(court)
    if not current:
        raise HTTPException(status_code=409, detail="No active replay to apply controls to")

    clip_id = payload.get("clipId")

    meta_in = payload.get("meta") or {}

    # ---- Speed: accept playbackRate or playbackSpeed ----
    playback_rate = meta_in.get("playbackRate")
    if playback_rate is None:
        playback_rate = payload.get("playbackRate")
    if playback_rate is None:
        playback_rate = meta_in.get("playbackSpeed") or payload.get("playbackSpeed")

    meta_patch: Dict[str, Any] = {}

    if playback_rate is not None:
        try:
            meta_patch["playbackRate"] = float(playback_rate)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid playbackRate/playbackSpeed")

    # ---- Zoom: accept zoom {scale,txNorm,tyNorm} or zoomScale + txNorm/tyNorm ----
    zoom_in = meta_in.get("zoom") or payload.get("zoom") or {}

    # Allow flat inputs too
    zoom_scale = zoom_in.get("scale")
    if zoom_scale is None:
        zoom_scale = meta_in.get("zoomScale") or payload.get("zoomScale")

    tx_norm = zoom_in.get("txNorm")
    if tx_norm is None:
        tx_norm = meta_in.get("txNorm") or payload.get("txNorm")

    ty_norm = zoom_in.get("tyNorm")
    if ty_norm is None:
        ty_norm = meta_in.get("tyNorm") or payload.get("tyNorm")

    # Only include zoom if at least scale exists (tx/ty optional default to 0 on TV)
    if zoom_scale is not None:
        try:
            zoom_obj: Dict[str, Any] = {"scale": float(zoom_scale)}
            if tx_norm is not None:
                zoom_obj["txNorm"] = float(tx_norm)
            if ty_norm is not None:
                zoom_obj["tyNorm"] = float(ty_norm)
            meta_patch["zoom"] = zoom_obj
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid zoom fields (scale/txNorm/tyNorm)")

    if not meta_patch:
        return {"ok": True, "noop": True}

    update_replay_meta(court, clip_id, meta_patch)
    return {"ok": True, "appliedToClipId": replay_state.get(court, {}).get("clipId"), "metaPatch": meta_patch}


def _detect_platform(user_agent: str) -> str:
    """Coarse platform bucket for the retrieval page. 'ios' covers iPhone/iPad."""
    ua = (user_agent or "").lower()
    if "android" in ua:
        return "android"
    if any(k in ua for k in ("iphone", "ipad", "ipod")):
        return "ios"
    # iPadOS Safari can report as Mac; treat touch-Mac as iOS-like is overkill here.
    return "other"


def build_highlights_html(court: str, items: List[Dict[str, Any]], platform: str = "other") -> str:
    """Player-facing grab-and-go retrieval page. Download button is first (the court
    is for playing, not reviewing). Delivery differs by platform:
      - iOS/iPadOS Safari: ONE zip (reliable single download) + encourage the app for
        one-tap saving straight to Photos. A reliable download + helpful upsell reads as
        a quality system, vs. intermittent multi-download which reads as broken.
      - Android: individual sequential downloads on one tap (reliable there; no zip, no
        extract step; separate videos land in the gallery).

    Branding: white page, Pickleball Eye mark at top, byP4D at the bottom, black
    download button with #EAFF32 text (the yellow sampled from the ball in the logo)."""
    cache_bust = str(int(time.time()))
    _m = re.fullmatch(r"court(\d+)", court, flags=re.IGNORECASE)
    court_label = f"Court {_m.group(1)}" if _m else court.upper()

    n = len(items)
    clip_word = "clip" if n == 1 else "clips"

    if not items:
        body = '<p class="empty">No clips yet. Press the highlight clips button courtside to capture one.</p>'
        script = ""
    elif platform == "android":
        # Individual sequential downloads via one button.
        urls = [f'{c["staticURL"]}?v={cache_bust}' for c in items]
        js_list = ",".join(f'"{u}"' for u in urls)
        body = f'''
      <a class="save" href="#" onclick="downloadAll();return false;">Download {n} {clip_word}</a>
      <p class="sub">{n} {clip_word} from {court_label}. They'll save to your device \u2014 review them later.</p>'''
        script = f'''
  <script>
    var CLIPS = [{js_list}];
    function downloadAll() {{
      CLIPS.forEach(function(u, i) {{
        setTimeout(function() {{
          var a = document.createElement('a');
          a.href = u;
          a.download = '{court}_highlight_' + (i+1) + '.mp4';
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
        }}, i * 700);
      }});
    }}
  </script>'''
    else:
        # iOS/iPadOS (and unknown): one reliable zip + app encouragement.
        zip_url = f'/api/{court}/highlights.zip?v={cache_bust}'
        body = f'''
      <a class="save" href="{zip_url}" download="{court}_highlights.zip">Download {n} {clip_word}</a>
      <p class="sub">{n} {clip_word} from {court_label}.</p>
      <div class="appcard">
        <div class="appttl">Want them straight in your Photos?</div>
        <div class="apptxt">Get the Pickleball Eye app to download your clips directly into your Photos library \u2014 one tap, every time.</div>
      </div>'''
        script = ""

    return f'''<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="theme-color" content="#ffffff">
  <title>Pickleball Eye \u2014 Highlights {court_label}</title>
  <style>
    :root {{ --pbe-yellow: #EAFF32; }}
    * {{ box-sizing: border-box; }}
    html, body {{ background:#ffffff; }}
    body {{
      margin:0; color:#000;
      font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;
      display:flex; flex-direction:column; min-height:100vh;
      -webkit-text-size-adjust:100%;
    }}
    .wrap {{
      flex:1 0 auto; width:100%; max-width:560px; margin:0 auto;
      padding:28px 20px 8px; text-align:center;
    }}
    .logo {{ display:block; width:100%; max-width:240px; height:auto; margin:0 auto 18px; }}
    h1 {{ font-size:20px; font-weight:700; margin:0 0 4px; color:#000; letter-spacing:.2px; }}
    .court {{ font-size:15px; font-weight:600; color:#000; opacity:.65; margin:0 0 26px; }}

    a.save {{
      display:block; text-align:center; padding:20px 18px;
      background:#000; color:var(--pbe-yellow); text-decoration:none;
      border-radius:14px; font-weight:800; font-size:19px; letter-spacing:.3px;
      border:2px solid #000; -webkit-tap-highlight-color:transparent;
    }}
    a.save:active {{ background:#1a1a1a; }}

    .sub {{ font-size:14px; color:#000; opacity:.7; line-height:1.45; margin:16px 0 0; }}
    .empty {{ font-size:16px; color:#000; opacity:.6; margin:48px 0; }}

    .appcard {{
      margin-top:26px; padding:18px; background:#fff;
      border:2px solid #000; border-radius:14px; text-align:left;
    }}
    .appttl {{ font-weight:800; font-size:15px; color:#000; margin-bottom:6px; }}
    .apptxt {{ font-size:14px; color:#000; opacity:.8; line-height:1.45; }}

    footer {{ flex-shrink:0; padding:28px 20px calc(26px + env(safe-area-inset-bottom)); text-align:center; }}
    .byp4d {{ display:block; width:100%; max-width:190px; height:auto; margin:0 auto; }}
  </style>
</head>
<body>
  <div class="wrap">
    <img class="logo" src="/static/brand/PickleballEyeWithLogo3x.png?v={cache_bust}" alt="Pickleball Eye"/>
    <h1>Your Highlights</h1>
    <p class="court">{court_label}</p>
    {body}
  </div>
  <footer>
    <img class="byp4d" src="/static/brand/byP4D.png?v={cache_bust}" alt="by Pickleball4D"/>
  </footer>{script}
</body>
</html>'''


def build_tv_html(court: str) -> str:
    # Naming convention (tolerant matching handled by find_decal):
    #   static/decals/lowerRight_*.(png|jpg|jpeg|webp)
    #   static/decals/upperRight_*.(png|jpg|jpeg|webp)
    lower_right = find_decal("lowerRight")
    upper_right = find_decal("upperRight")
    
    center = find_decal("center")
    cfg = load_decal_config()

    # Defaults (used if decals.json missing or key not provided)
    ur_max_h = cfg.get("upperRight", {}).get("maxH", "50vh")
    ur_max_w = cfg.get("upperRight", {}).get("maxW", "50vw")
    lr_max_h = cfg.get("lowerRight", {}).get("maxH", "50vh")
    lr_max_w = cfg.get("lowerRight", {}).get("maxW", "50vw")
    c_max_h  = cfg.get("center", {}).get("maxH",  "50vh")
    c_max_w  = cfg.get("center", {}).get("maxW",  "50vw")


    # cache-bust so TVs don't keep old images forever
    cache_bust = str(int(time.time()))

    lr_src = f"/static/{lower_right}?v={cache_bust}" if lower_right else ""
    ur_src = f"/static/{upper_right}?v={cache_bust}" if upper_right else ""
    c_src = f"/static/{center}?v={cache_bust}" if center else ""

    return f"""
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
  <style>
    body {{
      margin: 0;
      background: black;
      color: white;
      font-family: Arial;
      overflow: hidden;
    }}

    /* Prevent browser "double-tap" / gesture zoom side effects on embedded TVs */
    html, body {{ touch-action: manipulation; }}

    /* Display layers */
    .mode {{
      position: fixed;
      inset: 0;
      display: none;
      z-index: 10;
    }}
    #scoreMode {{ display: block; }}

    #kitchenMode, #replayMode {{
      z-index: 100;
      background: black;
    }}
    #kitchenImg {{
      width: 100vw;
      height: 100vh;
      object-fit: contain;
    }}
    #replayVideo {{
      width: 100vw;
      height: 100vh;
      object-fit: contain;
      /* Allow JS-driven zoom/pan transforms */
      transform-origin: 0 0;
    }}


    /* Court: upper-left, bigger */
    .court {{
      position: fixed;
      left: 40px;
      top: 20px;
      font-size: clamp(48px, 7vw, 96px);
      font-weight: 800;
      letter-spacing: 1px;
      text-transform: uppercase;
    }}

    /* Decals: auto-size (keep aspect ratio) */
    .decal {{
      position: fixed;
      z-index: 50;
      object-fit: contain;
      height: auto;
      width: auto;
      opacity: 0.98;
    }}

    /* position + size caps come from decals.json (with defaults) */
    .decal.upperRight {{ right: 40px; top: 20px; max-height: {ur_max_h}; max-width: {ur_max_w}; }}
    .decal.lowerRight {{ right: 40px; bottom: 20px; max-height: {lr_max_h}; max-width: {lr_max_w}; }}

    /* Center decal: top-center, below the match label */
    .decal.center {{
      margin-top: 0;
      left: 50%;
      top: 20px;
      transform: translateX(-50%);
      max-height: {c_max_h};
      max-width: {c_max_w};
    }}


    /* Hide decal if missing */
    img[data-empty="1"] {{ display: none; }}

    /* Center block */
    .center {{
      position: fixed;
      left: 50%;
      top: 66.7vh;              /* 1/3 from bottom = 66.7% from top */
      transform: translate(-50%, -50%);
      text-align: center;
      width: 100%;
    }}


    /* Labels above scores */
    .labels {{
      display: flex;
      justify-content: center;
      gap: 60px;
      font-size: 60px;
      opacity: 0.85;
      margin-bottom: 16px;
      letter-spacing: 0.5px;
    }}

    /* Scores row */
    .scores {{
      font-size: 240px;
      font-weight: 700;
    }}
        /* ---- section panel: bottom-left (QR + warning) ---- */
#connPanel {{
  position: fixed;
  bottom: 50px;
  left: 40px;    
  top: auto;
  z-index: 9999;
  outline: 4px solid red;
  background: rgba(255,0,0,0.15);
}}


    #connMsg {{
      display: none;
      font-size: 14px;
      line-height: 1.05;
      font-weight: 700;
      color: #ff3b30;
      text-shadow: 0 0 6px rgba(0,0,0,0.6);
      white-space: pre-line;
    }}
    
    /* Connect QR (bottom-left) */
    #connQRImg {{
      width: 160px;
      height: 160px;
      background: white;
      padding: 6px;
      border-radius: 8px;
      display: block;
    }}


/* ---- P4D QR (right-center) ---- */
    #p4dQRImg {{
      position: fixed;
      right: 40px;
      top: 50%;
      transform: translateY(-50%);
      z-index: 200;
      width: 160px;
      height: 160px;
      background: white;
      padding: 6px;
      border-radius: 8px;
      display: block;
    }}

    /* Bottom-center URL so it never overlaps the QR */
    #connURL {{
      position: fixed;
      left: 40px;
      bottom: 10px;
      transform: none;
      z-index: 200;
      font-size: 18px;
      font-weight: 700;
      opacity: 0.98;
      text-shadow: 0 0 8px rgba(0,0,0,0.75);
      padding: 4px 10px;
      border-radius: 10px;
      background: rgba(0,0,0,0.35);
      max-width: 92vw;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      pointer-events: none;
    }}


  </style>
</head>

<body>


  <div class="court">{court.upper()}</div>

  <img class="decal center" id="centerDecal"
       src="{c_src}" data-empty="{'0' if c_src else '1'}" alt="Center Decal"/>

  <img class="decal upperRight" id="upperRightDecal"
       src="{ur_src}" data-empty="{'0' if ur_src else '1'}" alt="Upper Right Decal"/>

  <img class="decal lowerRight" id="lowerRightDecal"
       src="{lr_src}" data-empty="{'0' if lr_src else '1'}" alt="Lower Right Decal"/>

  <!-- Display modes: Replay > Kitchen > Score -->
  <div id="replayMode" class="mode">
    <video id="replayVideo" playsinline muted autoplay loop></video>
  </div>

  <div id="kitchenMode" class="mode">
    <img id="kitchenImg" alt="Kitchen Bell"/>
  </div>

  <div id="scoreMode" class="mode">
    <div class="center">
      <div class="labels">
        <div id="topLabel">TOP</div>
        <div id="bottomLabel">BOTTOM</div>
      </div>

      <div class="scores">
        <span id="topScore">0</span> – <span id="bottomScore">0</span>
      </div>
    </div>
  </div>
  <!-- Bottom-left connection info -->
  <div id="connPanel">
    <!-- Give QR a real default src so it renders even if JS never runs -->
    <img id="connQRImg" alt="Connection QR" src="/api/server-qr.svg?v={cache_bust}"/>
  </div>

  <!-- Give URL a real default value so it renders even if JS never runs -->
  <div id="connURL">{_server_display_text}</div>


  <!-- P4D QR (right-center) -->
  <img id="p4dQRImg" alt="Pickleball4D QR" src="/api/p4d-qr.svg?v={cache_bust}"/>


<script>
  // ---- Connection panel (URL + QR) ----
//  const connQRImgEl = document.getElementById("connQRImg");
//  const connURLEl = document.getElementById("connURL");

//  async function refreshConnectionPanel() {{
//    try {{
//      const infoRes = await fetch(`/api/server-connection?v=${{Date.now()}}`);
//      const info = await infoRes.json();

      // Bottom-center URL
//      const url = info.url || "";
//      if (connURLEl) connURLEl.textContent = url;

      // QR (refresh to bust caches)
//      if (connQRImgEl) connQRImgEl.src = `/api/server-qr.svg?v=${{Date.now()}}`;
//    }} catch (e) {{
//      console.error("refreshConnectionPanel failed:", e);
//    }}
//  }}


  const court = "{court}";
  const topEl = document.getElementById("topScore");
  const bottomEl = document.getElementById("bottomScore");
  const topLabelEl = document.getElementById("topLabel");
  const bottomLabelEl = document.getElementById("bottomLabel");


  const scoreModeEl = document.getElementById("scoreMode");
  const kitchenModeEl = document.getElementById("kitchenMode");
  const kitchenImgEl = document.getElementById("kitchenImg");
  const replayModeEl = document.getElementById("replayMode");
  const replayVideoEl = document.getElementById("replayVideo");

  // ---- Kitchen carousel state ----
  let kitchenImages = [];
  let kitchenIndex = 0;
  let kitchenTimer = null;

  // ---- Replay state ----
  let replay = null; // staticURL, etc.
  let currentReplayClipId = null;
  let replayTimer = null; // auto-clear replay back to score after N seconds

  const REPLAY_MAX_MS = 10000; // play replay for 10s, then return to score

  function applyReplayMeta(meta) {{
    if (!replayVideoEl || !meta) return;

    // Speed
    if (typeof meta.playbackRate === "number" && isFinite(meta.playbackRate)) {{
      replayVideoEl.playbackRate = meta.playbackRate;
    }}

    // Zoom
    const zoom = meta.zoom;
    if (zoom && typeof zoom.scale === "number" && isFinite(zoom.scale)) {{
      const scale = zoom.scale;

      const txNorm = (typeof zoom.txNorm === "number" && isFinite(zoom.txNorm)) ? zoom.txNorm : 0;
      const tyNorm = (typeof zoom.tyNorm === "number" && isFinite(zoom.tyNorm)) ? zoom.tyNorm : 0;

      const w = replayVideoEl.clientWidth || 0;
      const h = replayVideoEl.clientHeight || 0;

      const txPx = txNorm * w;
      const tyPx = tyNorm * h;

      replayVideoEl.style.transformOrigin = "0 0";
      replayVideoEl.style.transform = `translate(${{txPx}}px, ${{tyPx}}px) scale(${{scale}})`;
    }} else {{
      // No zoom specified → reset
      replayVideoEl.style.transformOrigin = "0 0";
      replayVideoEl.style.transform = "none";
    }}
  }}



  function joinNames(arr) {{
    if (!arr || !Array.isArray(arr) || arr.length === 0) return null;
    const cleaned = arr.map(x => (x ?? "").toString().trim()).filter(Boolean);
    if (cleaned.length === 0) return null;
    return cleaned.join(" / ");
  }}

  function renderScore(payload) {{
    topEl.textContent = payload.topScore ?? 0;
    bottomEl.textContent = payload.bottomScore ?? 0;
  }}

  function renderUI(payload) {{
    const top = joinNames(payload.topNames);
    const bottom = joinNames(payload.bottomNames);
    topLabelEl.textContent = top ?? "TOP";
    bottomLabelEl.textContent = bottom ?? "BOTTOM";

    const venue = (payload.venue ?? "").toString().trim();
    const tournament = (payload.tournament ?? "").toString().trim();
    const combined = [venue, tournament].filter(Boolean).join(" • ");
  }}

  function showMode(which) {{
    // Priority: replay > kitchen > score
    replayModeEl.style.display = (which === "replay") ? "block" : "none";
    kitchenModeEl.style.display = (which === "kitchen") ? "block" : "none";
    scoreModeEl.style.display = (which === "score") ? "block" : "none";
  }}

  function stopKitchenTimer() {{
    if (kitchenTimer) {{
      clearTimeout(kitchenTimer);
      kitchenTimer = null;
    }}
  }}

  function stopReplayTimer() {{
    if (replayTimer) {{
      clearTimeout(replayTimer);
      replayTimer = null;
    }}
  }}

  function secondsUntilExpires(img) {{
    const now = Date.now() / 1000.0;
    const exp = Number(img.expiresUnix ?? 0);
    return Math.max(0, exp - now);
  }}

  function renderKitchenImage(url) {{
    // cache-bust so TVs refresh the latest image file
    kitchenImgEl.src = `${{url}}?v=${{Date.now()}}`;
  }}

  function scheduleNextKitchenTick(immediate=false) {{
    stopKitchenTimer();
    if (replay) return; // replay has priority
    if (!kitchenImages || kitchenImages.length === 0) {{
      showMode("score");
      return;
    }}

    showMode("kitchen");

    // clamp index
    kitchenIndex = kitchenIndex % kitchenImages.length;
    const img = kitchenImages[kitchenIndex];
    renderKitchenImage(img.staticURL);

    let delaySec = 2.0; // hard minimum per spec
    if (kitchenImages.length === 1) {{
      delaySec = Math.min(10.0, secondsUntilExpires(img));
    }}
    delaySec = Math.max(0.25, delaySec);

    kitchenTimer = setTimeout(() => {{
      // advance to next image
      kitchenIndex += 1;
      // prune locally (server will also prune)
      const now = Date.now() / 1000.0;
      kitchenImages = kitchenImages.filter(x => Number(x.expiresUnix ?? 0) > now);
      scheduleNextKitchenTick();
    }}, (immediate ? 0 : delaySec * 1000));
  }}

  async function syncKitchenFromServer() {{
    try {{
      const res = await fetch(`/api/${{court}}/kitchen-images`);
      const body = await res.json();
      kitchenImages = Array.isArray(body.images) ? body.images : [];
      kitchenIndex = 0;
    }} catch (e) {{
      // ignore
    }}
  }}

    function enterReplayMode(payload) {{
    replay = payload;
    currentReplayClipId = payload.clipId || null;

    stopKitchenTimer();
    stopReplayTimer();          // reset if a replay was already playing
    showMode("replay");

    const src = `${{payload.staticURL}}?v=${{Date.now()}}`;
    if (replayVideoEl.src !== src) replayVideoEl.src = src;

    // Apply any meta included with the replay upload (or defaults)
    applyReplayMeta(payload.meta || {{}});

    replayVideoEl.play().catch(() => {{}});

    // Play for REPLAY_MAX_MS, then tear down (falls back to score / kitchen).
    replayTimer = setTimeout(() => {{ exitReplayMode(); }}, REPLAY_MAX_MS);
  }}

  function exitReplayMode() {{
    stopReplayTimer();
    replay = null;
    currentReplayClipId = null;

    try {{
      replayVideoEl.pause();
      replayVideoEl.removeAttribute("src");
      replayVideoEl.load();
    }} catch (e) {{}}

    // reset transforms/rate
    replayVideoEl.style.transform = "none";
    replayVideoEl.playbackRate = 1.0;

    // fall back to kitchen if any, else score
    if (kitchenImages && kitchenImages.length > 0) {{
      scheduleNextKitchenTick(true);
    }} else {{
      showMode("score");
    }}
  }}



  async function loadInitial() {{
    const scoreRes = await fetch(`/api/${{court}}/score`);
    renderScore(await scoreRes.json());

    const uiRes = await fetch(`/api/${{court}}/ui?v=${{Date.now()}}`);

    renderUI(await uiRes.json());

    await syncKitchenFromServer();

    try {{
      const replayRes = await fetch(`/api/${{court}}/replay-video`);
      const r = await replayRes.json();
      if (r && r.staticURL) {{
        enterReplayMode(r);
        return;
      }}
    }} catch (e) {{}}

    // if no replay, try kitchen, else score
    if (kitchenImages.length > 0) scheduleNextKitchenTick(true);
    else showMode("score");
  }}
  loadInitial();

    setInterval(async () => {{
      try {{
        const uiRes = await fetch(`/api/${{court}}/ui?v=${{Date.now()}}`);
        renderUI(await uiRes.json());
      }} catch (e) {{}}
    }}, 1000);


//  refreshConnectionPanel();
//  setInterval(refreshConnectionPanel, 60 * 1000);


  const es = new EventSource(`/api/${{court}}/events`);
  es.onmessage = (evt) => {{
    try {{
      const msg = JSON.parse(evt.data);

if (msg.type === "score" || msg.type === "side") {{
  // Update score if payload looks like a score (side may or may not carry scores)
  if (msg.payload && (msg.payload.topScore !== undefined || msg.payload.bottomScore !== undefined)) {{
    renderScore(msg.payload);
  }}

  // Treat side exactly like score update for the player:
  // - stop replay immediately
  // - clear kitchen immediately
  if (replay) exitReplayMode();

  kitchenImages = [];
  kitchenIndex = 0;
  stopKitchenTimer();
  showMode("score");
}}

if (msg.type === "side") {{
  // Treat sideout the same as score update for the player:
  // - stop replay immediately on the TV
  // - clear kitchen immediately client-side
  if (replay) exitReplayMode();

  kitchenImages = [];
  kitchenIndex = 0;
  stopKitchenTimer();
  if (!replay) showMode("score");
}}


      if (msg.type === "ui") renderUI(msg.payload);

      if (msg.type === "kitchen_image_added") {{
        kitchenImages.push(msg.payload);
        kitchenImages.sort((a,b) => {{
          const aCap = String(a.captureTimestamp ?? "");
          const bCap = String(b.captureTimestamp ?? "");
          if (aCap < bCap) return -1;
          if (aCap > bCap) return 1;
          const aRec = Number(a.receivedUnix ?? 0);
          const bRec = Number(b.receivedUnix ?? 0);
          if (aRec < bRec) return -1;
          if (aRec > bRec) return 1;
          return String(a.imageID ?? "").localeCompare(String(b.imageID ?? ""));
        }});
        if (!replay) scheduleNextKitchenTick(true);
      }}

      if (msg.type === "kitchen_image_expired") {{
        kitchenImages = kitchenImages.filter(x => String(x.imageID) !== String(msg.imageID));
        if (!replay) scheduleNextKitchenTick(true);
      }}

      if (msg.type === "kitchen_cleared") {{
        kitchenImages = [];
        kitchenIndex = 0;
        stopKitchenTimer();
        if (!replay) showMode("score");
      }}


       // NEW: apply metadata updates (zoom/speed) to current replay
      // NOTE: replay_meta_updated payload.meta is a PATCH (often only speed or only zoom).
      // We must merge it into replay.meta so missing fields (like zoom) don't reset.
      if (msg.type === "replay_meta_updated") {{
        const payload = msg.payload || {{}};
        const clipId = payload.clipId || null;

        // If we have an active clip, ignore updates for other clips
        if (currentReplayClipId && clipId && clipId !== currentReplayClipId) return;

        const patch = payload.meta || {{}};

        // Merge PATCH into the current replay meta, then apply the full meta
        if (!replay) replay = {{}};
        if (!replay.meta) replay.meta = {{}};
        replay.meta = {{ ...replay.meta, ...patch }};

        applyReplayMeta(replay.meta);
      }}


      // REQUIRED: replay start
      if (msg.type === "replay_video_added") {{
        if (msg.payload && msg.payload.staticURL) enterReplayMode(msg.payload);
      }}

      // REQUIRED: replay stop/clear (already happens on score/side too)
      if (msg.type === "replay_cleared") {{
        exitReplayMode();
      }}


    }} catch (e) {{}}
  }};
</script>
</body>
</html>
"""




@app.get("/court{court_num}", response_class=HTMLResponse)
async def tv_page_courtnum(court_num: int):
    court = f"court{court_num}"
    return HTMLResponse(build_tv_html(court))



@app.on_event("startup")
async def _startup_tasks():
    # Initialize at boot
    global _server_ip, _server_url, _server_display_text, _server_last_change_unix
    _server_ip = _detect_local_ipv4()
    _server_url, _server_display_text = _compute_connection_strings(_server_ip)
    _server_last_change_unix = 0.0


    async def sweep_loop():
        while True:
            try:
                now = time.time()
                for court, _ in list(kitchen_state.items()):
                    _prune_expired_kitchen_images(court, now=now)
                for court, _ in list(highlight_state.items()):
                    _prune_expired_highlights(court, now=now)
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def ip_monitor_loop():
        global _server_ip, _server_url, _server_display_text, _server_last_change_unix
        while True:
            try:
                new_ip = _detect_local_ipv4()
                if new_ip and new_ip != _server_ip:
                    _server_ip = new_ip
                    _server_url, _server_display_text = _compute_connection_strings(_server_ip)
                    _server_last_change_unix = time.time()
                    await _bonjour_register(_server_ip)
            except Exception:
                pass
            await asyncio.sleep(60.0)
            
    await _bonjour_register(_server_ip)
    async def clip_sweep_loop():
        # Every served replay is saved to clips/ (buffer_api.save_clip). This
        # keeps the newest PBE_CLIP_KEEP (default 200) and deletes older ones,
        # except clips with an open referee request.
        while True:
            try:
                n = await asyncio.to_thread(_sweep_saved_clips)
                if n:
                    print(f"[clips] swept {n} expired clip(s)")
            except Exception as e:
                print(f"[clips] sweep error: {e}")
            await asyncio.sleep(30.0)

    asyncio.create_task(sweep_loop())
    asyncio.create_task(clip_sweep_loop())
    asyncio.create_task(ip_monitor_loop())
    if buffer_manager is not None:
        buffer_manager.start_all()
        print(f"[startup] replay buffers started: {[b.cam.short_name for b in buffer_manager.buffers]}")
    print("==============================================")
    if MOCK_CAMERAS:
        print("MOCK CAMERAS ON (PBE_MOCK_CAMERAS=1): replays come from mock_clips, not cameras")
    if _api_token_problem:
        print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
        print("PHONES WILL NOT BE ABLE TO CONNECT")
        print(f"  {_api_token_problem}")
        print("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
    print(f"THIS IS THE SERVER IP ADDRESS: {_server_ip}")
    print(f"THIS IS THE SERVER PORT: {SERVER_PORT}")
    print(f"THIS IS THE CONNECT URL USED FOR QR/TEXT: {_server_url}")
    print("==============================================")


@app.on_event("shutdown")
async def _shutdown_tasks():
    await _bonjour_unregister()
    if buffer_manager is not None:
        buffer_manager.stop_all()
