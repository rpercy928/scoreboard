# buffer_api.py
#
# Pickleball Eye — Step 4: the replay endpoint.
#
#   GET /replay?cam=C1NB&seconds=30   ->   an H.264 .mov (QuickTime), the newest
#   `seconds` of that camera's buffer, remuxed in memory and streamed back.
#
# This module is deliberately small and decoupled: it takes a `get_buffer`
# callable (in production, manager.get) and an optional token, and builds a
# FastAPI router. That keeps it testable with a fake buffer and no camera, and
# makes step-5 wiring a one-liner (app.include_router(make_buffer_router(...))).
#
# The request-classification logic is a pure function (clip_status_code) so it
# can be unit-tested like next_state, with no server involved.
#
import os
from typing import Callable, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Response

from pyav_buffer import CameraBuffer, REPLAY_SECONDS_MIN, REPLAY_SECONDS_MAX


# ---------------------------------------------------------------------------
# Pure request classification (Layer-1 unit-testable — no FastAPI, no camera)
# ---------------------------------------------------------------------------
def clip_status_code(seconds: int, cam_known: bool, buffer_ready: bool,
                       smin: int = REPLAY_SECONDS_MIN,
                       smax: int = REPLAY_SECONDS_MAX) -> int:
    """Map the facts of a replay request to an HTTP status code.

    Order: bad length (400) before unknown camera (404) before not-ready (503).
    Auth (401/403) is handled separately, before this is reached.
    """
    if seconds < smin or seconds > smax:
        return 400
    if not cam_known:
        return 404
    if not buffer_ready:
        return 503
    return 200


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------
def make_buffer_router(
    get_buffer: Callable[[str], Optional[CameraBuffer]],
    token: Optional[str] = None,
) -> APIRouter:
    """Build the /replay router.

    get_buffer(short_name) -> CameraBuffer or None (in production: manager.get).
    token: shared secret; if None, read PBE_API_TOKEN from the environment. When
    the resolved token is empty the gate is open (see the doc's auth section).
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

    @router.get("/replay")
    def replay(
        cam: str = Query(..., description="camera short name, e.g. C1NB"),
        seconds: int = Query(default=30,
                             description=f"clip length, {REPLAY_SECONDS_MIN}-{REPLAY_SECONDS_MAX}s"),
        authorization: Optional[str] = Header(default=None),
    ):
        check_token(authorization)                       # 401 / 403 first

        buf = get_buffer(cam)
        cam_known = buf is not None
        ready = cam_known and buf.is_ready
        code = clip_status_code(seconds, cam_known, ready)

        if code == 400:
            raise HTTPException(status_code=400,
                                detail=f"seconds must be {REPLAY_SECONDS_MIN}-{REPLAY_SECONDS_MAX}")
        if code == 404:
            raise HTTPException(status_code=404, detail=f"unknown camera '{cam}'")
        if code == 503:
            st = buf.status() if buf is not None else {}
            print(f"[replay] 503 {cam}: not ready (state={st.get('state')}, "
                  f"error={st.get('error') or 'none'})")
            raise HTTPException(status_code=503, detail=f"camera '{cam}' stream not ready")

        try:
            data, start, end = buf.grab_bytes(replay_seconds=seconds)
        except RuntimeError as e:                         # lost readiness in a race
            print(f"[replay] 503 {cam}: {e}")
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:                            # never a raw traceback
            print(f"[replay] 500 {cam}: {type(e).__name__}: {e}")
            raise HTTPException(status_code=500, detail=f"clip failed: {e}")

        return Response(
            content=data,
            media_type="video/quicktime",
            headers={
                "Content-Disposition": f'inline; filename="{cam}.mov"',
                # what was actually served (helps see serve-what-you-have)
                "X-Replay-Window": f"{start:.2f}-{end:.2f}",
                "Cache-Control": "no-store",
            },
        )

    return router
