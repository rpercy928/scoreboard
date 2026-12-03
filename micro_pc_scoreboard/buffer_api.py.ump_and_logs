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
import html
import os
import re
import time
from pathlib import Path
from urllib.parse import quote
from typing import Callable, Iterable, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from pyav_buffer import CameraBuffer, REPLAY_SECONDS_MIN, REPLAY_SECONDS_MAX


# ---------------------------------------------------------------------------
# Saved clips: every served replay is also written to disk so it can be
# re-served by ID and reviewed on the /clips page (referee review, and a record
# of what players looked at). sweep_clips() keeps the newest PBE_CLIP_KEEP
# (default 200) and deletes older ones. PBE_CLIP_RETENTION_SECONDS adds an
# optional age limit; 0 (default) = no age limit, count only.
# Disk: a 30 s clip is roughly 20-30 MB, so 200 clips is about 4-6 GB.
# ---------------------------------------------------------------------------
CLIP_DIR = Path(os.getenv("PBE_CLIP_DIR", "clips"))
CLIP_KEEP_COUNT = int(os.getenv("PBE_CLIP_KEEP", "200"))
CLIP_RETENTION_SECONDS = int(os.getenv("PBE_CLIP_RETENTION_SECONDS", "0"))
TMP_MAX_AGE_SECONDS = 120          # half-written files left by a crash
_CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def save_clip(cam: str, data: bytes) -> Optional[str]:
    """Write clip bytes to CLIP_DIR and return its clip ID, or None on failure.
    Writes to .tmp then renames, so a partial file is never served or swept
    mid-write."""
    try:
        CLIP_DIR.mkdir(parents=True, exist_ok=True)
        safe_cam = re.sub(r"[^A-Za-z0-9_]", "_", cam)[:40]
        clip_id = f"{safe_cam}-{int(time.time() * 1000)}"
        tmp = CLIP_DIR / f"{clip_id}.tmp"
        final = CLIP_DIR / f"{clip_id}.mov"
        tmp.write_bytes(data)
        os.replace(tmp, final)
        return clip_id
    except Exception as e:
        print(f"[clips] save failed for {cam}: {type(e).__name__}: {e}")
        return None


def sweep_clips(max_age: float = CLIP_RETENTION_SECONDS,
                keep: Iterable[str] = (),
                now: Optional[float] = None,
                keep_count: int = CLIP_KEEP_COUNT) -> int:
    """Delete saved clips beyond the newest keep_count, plus any older than
    max_age seconds when max_age > 0, plus stray .tmp files. Clip IDs in
    `keep` are never deleted (for pinning clips under referee review).
    Returns the number of files deleted."""
    if not CLIP_DIR.exists():
        return 0
    now = time.time() if now is None else now
    keep_set = set(keep)
    removed = 0
    movs = []
    for p in CLIP_DIR.iterdir():
        try:
            age = now - p.stat().st_mtime
        except Exception:
            continue
        if p.suffix == ".tmp":
            if age >= TMP_MAX_AGE_SECONDS:
                p.unlink(missing_ok=True)
                removed += 1
        elif p.suffix == ".mov" and p.stem not in keep_set:
            movs.append((age, p))
    movs.sort(key=lambda t: t[0])                      # newest first
    for i, (age, p) in enumerate(movs):
        too_many = keep_count > 0 and i >= keep_count
        too_old = max_age > 0 and age >= max_age
        if too_many or too_old:
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except Exception:
                pass
    return removed


def _court_of(cam: str) -> str:
    m = re.match(r"^C(\d+)", cam or "", re.IGNORECASE)
    return f"court{m.group(1)}" if m else ""


def list_clips(now: Optional[float] = None) -> list:
    """Saved clips still on disk, newest first."""
    if not CLIP_DIR.exists():
        return []
    now = time.time() if now is None else now
    out = []
    for p in CLIP_DIR.iterdir():
        if p.suffix != ".mov" or not _CLIP_ID_RE.fullmatch(p.stem):
            continue
        try:
            st = p.stat()
        except Exception:
            continue
        cam = p.stem.rsplit("-", 1)[0]
        expires = st.st_mtime + CLIP_RETENTION_SECONDS if CLIP_RETENTION_SECONDS > 0 else None
        out.append({
            "clipId": p.stem,
            "cam": cam,
            "court": _court_of(cam),
            "capturedUnix": st.st_mtime,
            "expiresUnix": expires,
            "secondsLeft": max(0, int(expires - now)) if expires else None,
            "bytes": st.st_size,
        })
    out.sort(key=lambda c: c["capturedUnix"], reverse=True)
    return out


def _clips_page(clips: list, token_q: str, court: str = "", cam: str = "") -> str:
    """Review page: the saved camera clips, newest first, filterable by court
    and camera. Each row: Play (opens in the browser) and Download."""
    tq = f"&token={quote(token_q)}" if token_q else ""
    play_q = f"?token={quote(token_q)}" if token_q else ""
    courts = sorted({c["court"] for c in clips if c["court"]}, key=lambda c: (len(c), c))
    cams = sorted({c["cam"] for c in clips if not court or c["court"] == court})
    shown = [c for c in clips
             if (not court or c["court"] == court) and (not cam or c["cam"] == cam)]

    def link(label, crt, cm, on):
        q = f"?token={quote(token_q)}" if token_q else "?"
        if crt: q += f"&court={quote(crt)}"
        if cm:  q += f"&cam={quote(cm)}"
        cls = "chip on" if on else "chip"
        return f'<a class="{cls}" href="/clips{q}">{html.escape(label)}</a>'

    court_bar = link("All courts", "", "", not court) + "".join(
        link(c, c, "", court == c and not cam) for c in courts)
    cam_bar = (link("All cameras", court, "", not cam) + "".join(
        link(m, court, m, cam == m) for m in cams)) if cams else ""

    rows = []
    for i, c in enumerate(shown, 1):
        cid = html.escape(c["clipId"])
        when = time.strftime("%a %b %d  %I:%M:%S %p", time.localtime(c["capturedUnix"]))
        mb = c["bytes"] / 1_000_000
        left = (f' &middot; <span class="left" data-exp="{c["expiresUnix"]:.0f}"></span>'
                if c["expiresUnix"] else "")
        rows.append(f"""
      <div class="row">
        <div class="n">{i}</div>
        <div class="info"><b>{html.escape(c["cam"])}</b> &middot; {html.escape(c["court"])}<br>
          {when} &middot; {mb:.0f} MB{left}</div>
        <a class="btn" href="/clip/{cid}{play_q}" target="_blank">Play</a>
        <a class="btn dl" href="/clip/{cid}?dl=1{tq}">Download</a>
      </div>""")
    body = "".join(rows) or '<p class="empty">No saved clips.</p>'
    total_mb = sum(c["bytes"] for c in clips) / 1_000_000
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PbEye Clips</title>
<style>
  body {{ margin:0; padding:12px; background:#111; color:#eee; font-family:-apple-system,Arial,sans-serif; }}
  h1 {{ font-size:20px; margin:4px 0 6px; }}
  .sub {{ color:#888; font-size:14px; margin-bottom:10px; }}
  .bar {{ display:flex; flex-wrap:wrap; gap:6px; margin:6px 0; }}
  .chip {{ padding:6px 10px; border-radius:14px; background:#2a2a2a; color:#ccc; text-decoration:none; font-size:14px; }}
  .chip.on {{ background:#2a6ef2; color:#fff; }}
  .row {{ display:flex; align-items:center; gap:8px; padding:10px 0; border-bottom:1px solid #333; }}
  .n {{ width:30px; color:#777; text-align:right; }}
  .info {{ flex:1; font-size:15px; line-height:1.4; }}
  .left {{ color:#F2CE5C; }}
  .btn {{ padding:10px 14px; border-radius:10px; background:#2a6ef2; color:#fff; text-decoration:none; font-weight:600; }}
  .btn.dl {{ background:#444; }}
  .empty {{ color:#999; }}
</style></head>
<body>
  <h1>Saved camera clips</h1>
  <div class="sub">Newest {CLIP_KEEP_COUNT} kept &middot; {len(clips)} on disk ({total_mb:,.0f} MB) &middot;
    showing {len(shown)} &middot; <a class="chip" href="javascript:location.reload()">Refresh</a></div>
  <div class="bar">{court_bar}</div>
  <div class="bar">{cam_bar}</div>
  {body}
<script>
  function tick() {{
    const now = Date.now() / 1000;
    document.querySelectorAll(".left").forEach(el => {{
      const s = Math.max(0, Math.floor(Number(el.dataset.exp) - now));
      el.textContent = s > 0 ? `${{Math.floor(s/60)}}:${{String(s%60).padStart(2,"0")}} left` : "expired";
    }});
  }}
  tick(); setInterval(tick, 1000);
</script>
</body></html>"""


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

    def check_token(authorization: Optional[str], token_q: Optional[str] = None) -> None:
        if not tok:
            return
        if token_q is not None:                 # ?token= for Safari (no headers)
            if token_q != tok:
                raise HTTPException(status_code=403, detail="Invalid token")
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

        headers = {
            "Content-Disposition": f'inline; filename="{cam}.mov"',
            # what was actually served (helps see serve-what-you-have)
            "X-Replay-Window": f"{start:.2f}-{end:.2f}",
            "Cache-Control": "no-store",
        }
        clip_id = save_clip(cam, data)        # None on failure; replay still served
        if clip_id:
            headers["X-Clip-Id"] = clip_id

        return Response(
            content=data,
            media_type="video/quicktime",
            headers=headers,
        )

    @router.get("/clips")
    def clips_index(
        format: str = Query(default="html", description="html or json"),
        court: str = Query(default="", description="filter, e.g. court1"),
        cam: str = Query(default="", description="filter, e.g. C1BN"),
        token: Optional[str] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        check_token(authorization, token)
        clips = list_clips()
        if format == "json":
            return JSONResponse({"clips": clips, "keepCount": CLIP_KEEP_COUNT,
                                 "retentionSeconds": CLIP_RETENTION_SECONDS},
                                headers={"Cache-Control": "no-store"})
        return HTMLResponse(_clips_page(clips, token or "", court.lower(), cam.upper()),
                            headers={"Cache-Control": "no-store"})

    @router.get("/clip/{clip_id}")
    def get_clip(
        clip_id: str,
        dl: int = Query(default=0, description="1 = download instead of play"),
        token: Optional[str] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        check_token(authorization, token)
        if not _CLIP_ID_RE.fullmatch(clip_id):          # blocks path traversal
            raise HTTPException(status_code=400, detail="bad clip id")
        path = CLIP_DIR / f"{clip_id}.mov"
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"clip '{clip_id}' expired or unknown")
        disp = "attachment" if dl else "inline"
        return FileResponse(
            path,
            media_type="video/quicktime",
            headers={
                "X-Clip-Id": clip_id,
                "Cache-Control": "no-store",
                "Content-Disposition": f'{disp}; filename="{clip_id}.mov"',
            },
        )

    return router
