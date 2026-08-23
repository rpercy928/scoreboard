# bi_replay.py
import hashlib
import os
import time
from typing import Any, Dict, Optional

import requests
from fastapi import APIRouter, Header, HTTPException, Response

router = APIRouter(tags=["blueiris"])

BI_BASE_URL = os.getenv("BI_BASE_URL", "http://127.0.0.1:81")
BI_USER = os.getenv("BI_USER", "")
BI_PASS = os.getenv("BI_PASS", "")
API_TOKEN = os.getenv("PBE_API_TOKEN", "")  # optional shared secret

POLL_INTERVAL_SEC = 0.4
POLL_TIMEOUT_SEC = 20.0


def md5_hex(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def require_token(auth: Optional[str]) -> None:
    if not API_TOKEN:
        return
    if not auth or not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = auth.split(" ", 1)[1].strip()
    if token != API_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid token")


class BlueIrisClient:
    def __init__(self, base_url: str, user: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.session = requests.Session()
        self.session_key: Optional[str] = None

    def _json(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        r = self.session.post(f"{self.base_url}/json", json=payload, timeout=10)
        r.raise_for_status()
        return r.json()

    def login(self) -> None:
        r1 = self._json({"cmd": "login"})
        session_key = r1.get("session")
        if not session_key:
            raise RuntimeError(f"No session key in response: {r1}")

        response = md5_hex(f"{self.user}:{session_key}:{self.password}")
        r2 = self._json({"cmd": "login", "session": session_key, "response": response})
        if r2.get("result") != "success":
            raise RuntimeError(f"Login failed: {r2}")

        self.session_key = session_key

    def cliplist_latest(self, camera_short_name: str) -> Dict[str, Any]:
        assert self.session_key
        return self._json(
            {"cmd": "cliplist", "session": self.session_key, "camera": camera_short_name, "num": 1}
        )

    def export_start(self, record_locator: str, startms: int, fmt: str = "mp4") -> Dict[str, Any]:
        assert self.session_key
        return self._json(
            {"cmd": "export", "session": self.session_key, "path": record_locator, "startms": startms, "format": fmt}
        )

    def export_status(self) -> Dict[str, Any]:
        assert self.session_key
        return self._json({"cmd": "export", "session": self.session_key})

    def logout(self) -> None:
        if self.session_key:
            try:
                self._json({"cmd": "logout", "session": self.session_key})
            except Exception:
                pass
        self.session_key = None


def pick_record_locator(cliplist_response: Dict[str, Any]) -> str:
    data = cliplist_response.get("data") or cliplist_response.get("clips") or []
    if not data:
        raise RuntimeError(f"No clips returned: {cliplist_response}")
    first = data[0]
    locator = first.get("path") or first.get("db") or first.get("record")
    if not locator:
        raise RuntimeError(f"No record locator found in clip entry: {first}")
    return locator


def estimate_startms_for_last_seconds(clip_entry: Dict[str, Any], seconds: int) -> int:
    dur_ms = None
    for key in ("ms", "msec", "durms", "lenms", "durationms"):
        if isinstance(clip_entry.get(key), (int, float)):
            dur_ms = int(clip_entry[key])
            break
    if dur_ms is None:
        for key in ("sec", "secs", "dur", "duration"):
            if isinstance(clip_entry.get(key), (int, float)):
                dur_ms = int(float(clip_entry[key]) * 1000)
                break
    if dur_ms is None:
        return 0
    return max(0, dur_ms - seconds * 1000)


@router.get("/replay")
def replay(
    cam: str,
    seconds: int = 30,
    authorization: Optional[str] = Header(default=None),
):
    require_token(authorization)

    if not BI_USER or not BI_PASS:
        raise HTTPException(status_code=500, detail="BI_USER / BI_PASS not configured on server")

    if seconds < 1 or seconds > 120:
        raise HTTPException(status_code=400, detail="seconds must be 1..120")

    bi = BlueIrisClient(BI_BASE_URL, BI_USER, BI_PASS)
    try:
        bi.login()

        cliplist = bi.cliplist_latest(cam)
        data = cliplist.get("data") or cliplist.get("clips") or []
        if not data:
            raise HTTPException(status_code=404, detail=f"No clips found for camera {cam}")

        clip_entry = data[0]
        locator = pick_record_locator(cliplist)
        startms = estimate_startms_for_last_seconds(clip_entry, seconds)

        start_resp = bi.export_start(locator, startms=startms, fmt="mp4")

        # Poll until BI gives us an export filename/path
        t0 = time.time()
        export_ref = None

        while time.time() - t0 < POLL_TIMEOUT_SEC:
            # Some versions include file/path immediately:
            export_ref = export_ref or start_resp.get("file") or start_resp.get("filename") or start_resp.get("path") or start_resp.get("url")

            if export_ref:
                break

            st = bi.export_status()
            items = st.get("data") or st.get("exports") or []
            if isinstance(items, list):
                for it in items:
                    state = (it.get("status") or it.get("state") or "").lower()
                    fname = it.get("file") or it.get("filename") or it.get("path")
                    if fname and ("done" in state or "complete" in state or state == "success"):
                        export_ref = fname
                        break

            if export_ref:
                break
            time.sleep(POLL_INTERVAL_SEC)

        if not export_ref:
            raise HTTPException(status_code=504, detail="Export timed out or no output filename")

        # Download exported clip
        if export_ref.startswith("http://") or export_ref.startswith("https://"):
            download_url = export_ref
        else:
            # Many BI setups can serve exported files via /file/<name>
            download_url = f"{BI_BASE_URL}/file/{export_ref.lstrip('/')}"

        r = bi.session.get(download_url, timeout=30)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Download failed {r.status_code} from {download_url}")

        return Response(content=r.content, media_type="video/mp4")

    finally:
        bi.logout()
