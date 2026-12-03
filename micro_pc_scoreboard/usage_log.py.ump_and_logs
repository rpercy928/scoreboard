# usage_log.py
#
# Pickleball Eye - usage log.
#
# Records every time a device:
#   replay     - asks for a camera clip           (GET  /replay?cam=C1BN)
#   pingpong   - sends a ping-pong clip to the TV  (POST /api/court1/replay-video)
#   highlight  - presses Highlight Clip            (POST /api/court1/highlight)
#   download   - downloads highlight clips         (GET  /api/court1/highlights.zip)
#
# Each event is one line in logs/usage_log.csv (opens in Excel) and one line
# in the server window. Running tallies per court (today and all time) are on
#   http://192.168.8.10:8080/api/usage          (page)
#   http://192.168.8.10:8080/api/usage.csv      (the raw log, downloads)
#
# Tallies are rebuilt from the CSV at startup, so a restart does not reset them.
# Logging never breaks a request: any logging error is printed and ignored.
#
# Wiring (in app.py, right after app.mount(...)):
#     import usage_log
#     usage_log.install(app)

import csv
import html
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime

from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse

LOG_PATH = os.path.join("logs", "usage_log.csv")
FIELDS = ["date", "time", "event", "court", "camera", "status",
          "seconds", "bytes", "ms", "device_ip"]
EVENTS = ("replay", "pingpong", "highlight", "download")

_lock = threading.Lock()
# _tally[date][court][event] = count ; _cams[date][court][camera] = count
_tally = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
_cams = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
# Last camera each device asked for, per court: a ping-pong clip is made from it.
_last_cam = {}

_COURT_PATH = re.compile(r"^/api/(court\d+)/(replay-video|highlight|highlights\.zip)$",
                         re.IGNORECASE)


def _court_of_cam(cam):
    m = re.match(r"^C(\d+)", cam or "", re.IGNORECASE)
    return f"court{m.group(1)}" if m else ""


def _count(row):
    d, c, e = row["date"], row["court"] or "?", row["event"]
    _tally[d][c][e] += 1
    if e == "replay" and row.get("camera"):
        _cams[d][c][row["camera"]] += 1


def _load():
    """Rebuild tallies from the existing log."""
    if not os.path.isfile(LOG_PATH):
        return
    try:
        with open(LOG_PATH, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("event") in EVENTS and str(row.get("status", "")).startswith("2"):
                    _count(row)
    except Exception as e:
        print(f"[usage] could not read {LOG_PATH}: {e}")


def record(event, court="", camera="", status=200, seconds="", nbytes="",
           ms="", device_ip=""):
    try:
        now = datetime.now()
        row = {
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "event": event, "court": court, "camera": camera,
            "status": status, "seconds": seconds, "bytes": nbytes,
            "ms": ms, "device_ip": device_ip,
        }
        with _lock:
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            new = not os.path.isfile(LOG_PATH)
            with open(LOG_PATH, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
            ok = str(status).startswith("2")
            if ok:
                _count(row)
            today = _tally[row["date"]][court or "?"]
        summary = ", ".join(f"{today[e]} {e}" for e in EVENTS if today[e])
        flag = "" if ok else f"  FAILED ({status})"
        cam = f" {camera}" if camera else ""
        print(f"[usage] {row['time']} {court or '?'} {event}{cam}{flag}"
              f"  | today {court or '?'}: {summary or 'none yet'}")
    except Exception as e:
        print(f"[usage] log error: {type(e).__name__}: {e}")


def _page():
    today = datetime.now().strftime("%Y-%m-%d")
    with _lock:
        courts = sorted({c for d in _tally for c in _tally[d]} | {"court1", "court3"},
                        key=lambda c: (len(c), c))
        all_time = {c: {e: sum(_tally[d][c][e] for d in _tally) for e in EVENTS}
                    for c in courts}
        today_t = {c: {e: _tally[today][c][e] for e in EVENTS} for c in courts}
        cams_today = {c: dict(sorted(_cams[today][c].items())) for c in courts}
        cams_all = {}
        for c in courts:
            agg = defaultdict(int)
            for d in _cams:
                for cam, n in _cams[d][c].items():
                    agg[cam] += n
            cams_all[c] = dict(sorted(agg.items()))
        days = sorted(_tally.keys(), reverse=True)[:14]
        by_day = [(d, {c: {e: _tally[d][c][e] for e in EVENTS} for c in courts})
                  for d in days]

    def table(title, data):
        head = "".join(f"<th>{e}</th>" for e in EVENTS)
        rows = "".join(
            f"<tr><td><b>{html.escape(c)}</b></td>"
            + "".join(f"<td>{data[c][e]}</td>" for e in EVENTS) + "</tr>"
            for c in courts)
        return f"<h2>{title}</h2><table><tr><th>court</th>{head}</tr>{rows}</table>"

    def cam_table(title, data):
        rows = "".join(
            f"<tr><td><b>{html.escape(c)}</b></td><td>"
            + (", ".join(f"{html.escape(k)}: {v}" for k, v in data[c].items()) or "none")
            + "</td></tr>" for c in courts)
        return f"<h2>{title}</h2><table><tr><th>court</th><th>replays by camera</th></tr>{rows}</table>"

    day_rows = "".join(
        f"<tr><td>{d}</td>" + "".join(
            f"<td>{' / '.join(str(t[c][e]) for e in ('replay', 'pingpong'))}</td>"
            for c in courts) + "</tr>"
        for d, t in by_day)
    day_head = "".join(f"<th>{html.escape(c)}<br><small>replay / pingpong</small></th>"
                       for c in courts)

    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30"><title>PbEye Usage</title>
<style>
 body{{font-family:-apple-system,Arial,sans-serif;margin:16px;background:#111;color:#eee}}
 table{{border-collapse:collapse;margin-bottom:18px}}
 th,td{{border:1px solid #444;padding:6px 10px;text-align:center}}
 th{{background:#222}} h2{{font-size:18px;margin:18px 0 6px}} a{{color:#8ab4ff}}
</style></head><body>
<h1>Pickleball Eye usage</h1>
<p>Successful events only. Refreshes every 30 s.
 <a href="/api/usage.csv">Download full log (CSV)</a></p>
{table("Today (" + today + ")", today_t)}
{cam_table("Today: replays by camera", cams_today)}
{table("All time", all_time)}
{cam_table("All time: replays by camera", cams_all)}
<h2>Last 14 days</h2><table><tr><th>date</th>{day_head}</tr>{day_rows}</table>
</body></html>"""


def install(app):
    """Add the request watcher and the /api/usage pages to the app."""
    _load()

    @app.middleware("http")
    async def _usage_watch(request: Request, call_next):
        path = request.url.path
        m = _COURT_PATH.match(path)
        watch = path == "/replay" or (m is not None)
        if not watch:
            return await call_next(request)

        t0 = time.perf_counter()
        status = 500
        response = None
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            ms = int((time.perf_counter() - t0) * 1000)
            ip = request.client.host if request.client else ""
            if path == "/replay":
                cam = request.query_params.get("cam", "")
                court = _court_of_cam(cam)
                if str(status).startswith("2"):
                    _last_cam[(ip, court)] = cam
                record("replay", court, cam, status,
                       seconds=request.query_params.get("seconds", "30"),
                       nbytes=(response.headers.get("content-length", "") if response else ""),
                       ms=ms, device_ip=ip)
            else:
                court, kind = m.group(1).lower(), m.group(2).lower()
                if kind == "replay-video" and request.method == "POST":
                    record("pingpong", court, _last_cam.get((ip, court), ""), status,
                           nbytes=request.headers.get("content-length", ""),
                           ms=ms, device_ip=ip)
                elif kind == "highlight" and request.method == "POST":
                    record("highlight", court, "", status, ms=ms, device_ip=ip)
                elif kind == "highlights.zip" and request.method == "GET":
                    record("download", court, "", status,
                           nbytes=(response.headers.get("content-length", "") if response else ""),
                           ms=ms, device_ip=ip)

    @app.get("/api/usage", response_class=HTMLResponse)
    async def usage_page():
        return HTMLResponse(_page(), headers={"Cache-Control": "no-store"})

    @app.get("/api/usage.csv")
    async def usage_csv():
        if not os.path.isfile(LOG_PATH):
            return HTMLResponse("No usage logged yet.")
        return FileResponse(LOG_PATH, media_type="text/csv",
                            filename="pbeye_usage_log.csv")

    print(f"[usage] logging to {LOG_PATH}; tallies at /api/usage")
