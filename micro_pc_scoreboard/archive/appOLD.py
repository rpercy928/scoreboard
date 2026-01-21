from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pathlib import Path
from typing import Dict, Any, Optional, List
import asyncio, json, time
from fastapi import UploadFile, File, Form
import os
import re



app = FastAPI(title="Pickleball Eye Scoreboard Host")
app.mount("/static", StaticFiles(directory="static"), name="static")

class ScoreUpdate(BaseModel):
    matchID: str
    courtID: str
    timestamp: str  # ISO-8601 string
    topScore: int
    bottomScore: int
    server: Optional[str] = None

score_state: Dict[str, Dict[str, Any]] = {}
court_queues: Dict[str, "asyncio.Queue[str]"] = {}

def get_queue(court: str) -> "asyncio.Queue[str]":
    if court not in court_queues:
        court_queues[court] = asyncio.Queue()
    return court_queues[court]

def set_score(court: str, payload: Dict[str, Any]) -> None:
    score_state[court] = payload
    msg = json.dumps({"type": "score", "court": court, "payload": payload})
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
    return JSONResponse(ui_state.get(court) or {})
    
    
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


@app.post("/api/{court}/score")
async def post_score(court: str, update: ScoreUpdate):
    if update.courtID != court:
        raise HTTPException(status_code=400, detail="courtID does not match URL court")
    set_score(court, update.model_dump())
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

    return {
        "ok": True,
        "savedAs": str(out_path),
        "staticURL": f"/static/uploads/{court}/kitchen-image/{filename}",
        "bytes": len(data),
        "meta": meta
    }

@app.post("/api/{court}/replay-video")
async def upload_replay_video(
    court: str,
    metadata: str = Form(...),
    file: UploadFile = File(...)
):
    try:
        meta = json.loads(metadata)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid metadata JSON: {e}")

    filename = safe_name(meta.get("fileName") or file.filename or "replay.mp4")

    out_dir = UPLOADS_DIR / court / "replay-video"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename

    data = await file.read()
    out_path.write_bytes(data)

    return {
        "ok": True,
        "savedAs": str(out_path),
        "staticURL": f"/static/uploads/{court}/replay-video/{filename}",
        "bytes": len(data),
        "meta": meta
    }


def build_tv_html(court: str) -> str:
    # Naming convention (tolerant matching handled by find_decal):
    #   static/decals/lowerRight_*.(png|jpg|jpeg|webp)
    #   static/decals/upperRight_*.(png|jpg|jpeg|webp)
    lower_right = find_decal("lowerRight")
    upper_right = find_decal("upperRight")
    
    center = find_decal("center")
    cfg = load_decal_config()

    # Defaults (used if decals.json missing or key not provided)
    ur_max_h = cfg.get("upperRight", {}).get("maxH", "18vh")
    ur_max_w = cfg.get("upperRight", {}).get("maxW", "28vw")
    lr_max_h = cfg.get("lowerRight", {}).get("maxH", "18vh")
    lr_max_w = cfg.get("lowerRight", {}).get("maxW", "28vw")
    c_max_h  = cfg.get("center", {}).get("maxH",  "26vh")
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
  <style>
    body {{
      margin: 0;
      background: black;
      color: white;
      font-family: Arial;
      overflow: hidden;
    }}

    /* Court: upper-left, bigger */
    .court {{
      position: fixed;
      left: 20px;
      top: 20px;
      font-size: clamp(48px, 5vw, 96px);
      font-weight: 800;
      letter-spacing: 1px;
      text-transform: uppercase;
    }}

    /* Venue/Tournament label: top-center */
    .matchLabel {{
      position: fixed;
      left: 50%;
      top: 20px;
      transform: translateX(-50%);
      font-size: clamp(22px, 2.4vw, 54px);
      font-weight: 700;
      opacity: 0.92;
      max-width: 70vw;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      text-align: center;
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
    .decal.upperRight {{ right: 20px; top: 20px; max-height: {ur_max_h}; max-width: {ur_max_w}; }}
    .decal.lowerRight {{ right: 20px; bottom: 20px; max-height: {lr_max_h}; max-width: {lr_max_w}; }}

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
      text-align: center;
      margin-top: 34vh;
    }} 

    /* Labels above scores */
    .labels {{
      display: flex;
      justify-content: center;
      gap: 140px;
      font-size: 32px;
      opacity: 0.85;
      margin-bottom: 16px;
      letter-spacing: 0.5px;
    }}

    /* Scores row */
    .scores {{
      font-size: 120px;
      font-weight: 700;
    }}
  </style>
</head>

<body>
  <div class="court">{court.upper()}</div>
  <div class="matchLabel" id="matchLabel"></div>
  <img class="decal center" id="centerDecal"
       src="{c_src}" data-empty="{'0' if c_src else '1'}" alt="Center Decal"/>

  <img class="decal upperRight" id="upperRightDecal"
       src="{ur_src}" data-empty="{'0' if ur_src else '1'}" alt="Upper Right Decal"/>

  <img class="decal lowerRight" id="lowerRightDecal"
       src="{lr_src}" data-empty="{'0' if lr_src else '1'}" alt="Lower Right Decal"/>

  <div class="center">
    <div class="labels">
      <div id="topLabel">TOP</div>
      <div id="bottomLabel">BOTTOM</div>
    </div>

    <div class="scores">
      <span id="topScore">0</span> – <span id="bottomScore">0</span>
    </div>
  </div>

<script>
  const court = "{court}";
  const topEl = document.getElementById("topScore");
  const bottomEl = document.getElementById("bottomScore");
  const topLabelEl = document.getElementById("topLabel");
  const bottomLabelEl = document.getElementById("bottomLabel");
  const matchLabelEl = document.getElementById("matchLabel");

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
    matchLabelEl.textContent = combined;
  }}

  async function loadInitial() {{
    const scoreRes = await fetch(`/api/${{court}}/score`);
    renderScore(await scoreRes.json());

    const uiRes = await fetch(`/api/${{court}}/ui`);
    renderUI(await uiRes.json());
  }}
  loadInitial();

  const es = new EventSource(`/api/${{court}}/events`);
  es.onmessage = (evt) => {{
    try {{
      const msg = JSON.parse(evt.data);
      if (msg.type === "score") renderScore(msg.payload);
      if (msg.type === "ui") renderUI(msg.payload);
    }} catch (e) {{}}
  }};
</script>
</body>
</html>
"""




@app.get("/pickleballeye/{court}", response_class=HTMLResponse)
async def tv_page(court: str):
    return HTMLResponse(build_tv_html(court))

