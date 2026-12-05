# cameras_api.py
#
# Pickleball Eye — Step 3: the camera-names endpoint.
#
#   GET /cameras?court=1   ->   {"court": "court1",
#                                "cameras": [{"short_name": "C1NB",
#                                             "long_name": "Court 1 - North Baseline",
#                                             "position": "B1"}, ...]}
#
# position is the court-relative spot the camera covers (B1, B2, SA, SA1, SA2,
# SB, SB1, SB2, OH), read from the short name by camera_config. The iPad uses
# it to place the camera's button on the court drawing. Old compass names are
# already translated (C1NB -> B1). Older app builds simply ignore the field.
#
# The phone asks "what cameras does this court have?" and gets short + long
# names grouped together. It applies its own per-feature policy afterwards
# (e.g. Highlight Clip drops the baselines). The PC owns the DATA; the app owns
# the POLICY.
#
# Same shape as buffer_api: a pure selection function (testable with no FastAPI
# and no camera) plus a router factory, so wiring into app.py is a one-liner.
#
import os
from typing import Callable, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query

from camera_config import Camera


# ---------------------------------------------------------------------------
# Pure helpers (Layer-1 unit-testable — no FastAPI, no camera)
# ---------------------------------------------------------------------------
def normalize_court(value: str) -> str:
    """Fold the ways a court can be written down to one key.

    'court1' / 'Court 1' / '1' / ' COURT1 '  ->  '1'
    Lets the phone send a bare number while the config keeps 'court1'.
    """
    s = str(value).strip().lower().replace(" ", "")
    if s.startswith("court"):
        s = s[len("court"):]
    return s


def select_court_cameras(cameras: List[Camera], court: str,
                         include_disabled: bool = False) -> List[Camera]:
    """Every camera on the requested court, in config order.

    No highlight/baseline filtering happens here — that is the app's policy.
    Disabled cameras are omitted: 'enabled: false' means the camera does not
    exist as far as the rest of the system is concerned.
    """
    want = normalize_court(court)
    out = []
    for c in cameras:
        if normalize_court(c.court) != want:
            continue
        if not include_disabled and not c.enabled:
            continue
        out.append(c)
    return out


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------
def make_cameras_router(
    get_cameras: Callable[[], List[Camera]],
    token: Optional[str] = None,
) -> APIRouter:
    """Build the /cameras router.

    get_cameras() -> the full camera list (in production: lambda: cfg.cameras).
    token: shared secret; if None, read PBE_API_TOKEN from the environment. When
    the resolved token is empty the gate is open — same rule as /replay.
    """
    tok = os.getenv("PBE_API_TOKEN", "") if token is None else token

    def check_token(authorization: Optional[str]) -> None:
        if not tok:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        if authorization.split(" ", 1)[1].strip() != tok:
            raise HTTPException(status_code=403, detail="Invalid token")

    router = APIRouter()

    @router.get("/cameras")
    def cameras(
        court: str = Query(..., description="court number, e.g. 1 (or court1)"),
        authorization: Optional[str] = Header(default=None),
    ):
        check_token(authorization)                       # 401 / 403 first

        # get_cameras() raises when the config failed to load. Say so plainly:
        # a 503 naming the problem beats a 404 that looks like a wrong URL.
        try:
            all_cameras = get_cameras()
        except Exception as e:                           # noqa: BLE001
            raise HTTPException(status_code=503,
                                detail=f"camera configuration unavailable: {e}")

        cams = select_court_cameras(all_cameras, court)
        if not cams:
            raise HTTPException(status_code=404,
                                detail=f"no cameras configured for court '{court}'")

        return {
            # echo the config's own spelling of the court, not the caller's
            "court": cams[0].court,
            "cameras": [
                {"short_name": c.short_name, "long_name": c.long_name,
                 "position": getattr(c, "position", "")}
                for c in cams
            ],
        }

    return router
