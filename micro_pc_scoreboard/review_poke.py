# review_poke.py
#
# Pickleball Eye — step 5 test helper. Stands in for a replay station's
# Request Ruling button (which arrives in step 6), so the referee's Review
# list has something to show. Run it from the server folder while the server
# runs:
#
#     .venv/bin/python review_poke.py 1            request a ruling on court 1
#     .venv/bin/python review_poke.py 2 --line SB  court 2, line SB
#     .venv/bin/python review_poke.py 1 --replace  replace court 1's open request
#     .venv/bin/python review_poke.py --list       show open requests
#     .venv/bin/python review_poke.py --clear      cancel every open request
#
# Options:
#     --url http://192.168.4.23:8080   server address (default http://127.0.0.1:8080)
#     --token XXXX                     token (default: PBE_API_TOKEN from .env here)
#
# Each request first fetches a 30-second replay from the court's first camera,
# exactly as a line tap does, so the request points at a real saved clip.
# Needs nothing beyond Python itself. Don't run --clear at a venue during play.
#
import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = "http://127.0.0.1:8080"
TOKEN = ""


def read_token_from_env() -> str:
    env = Path(".env")
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("PBE_API_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def call(method: str, path: str, body: dict = None, raw: bool = False):
    """Returns (status, json_or_bytes, headers). Never raises on HTTP errors."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(URL + path, data=data, method=method)
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            return r.status, (payload if raw else json.loads(payload or b"null")), dict(r.headers)
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload or b"null"), dict(e.headers)
        except ValueError:
            return e.code, payload, dict(e.headers)
    except urllib.error.URLError as e:
        raise SystemExit(f"Cannot reach {URL}: {e.reason}. Is the server running?")


def show_open() -> list:
    status, body, _ = call("GET", "/api/review/requests")
    if status != 200:
        raise SystemExit(f"List failed: {status} {body}")
    rows = body.get("requests", []) + body.get("yours", [])
    if not rows:
        print("No open requests.")
    for r in rows:
        who = f"claimed by {r['claimedBy']}" if r.get("claimedBy") else "waiting"
        print(f"  {r['requestId']}  {r['court']:<8} line {r['line'] or '-':<6} "
              f"{who}, {r['waitingSeconds']} s")
    return rows


def clear_all() -> None:
    rows = show_open()
    for r in rows:
        call("POST", f"/api/review/requests/{r['requestId']}/cancel", {})
    if rows:
        print(f"Cancelled {len(rows)} request(s).")


def poke(court: str, line: str, replace: bool) -> None:
    status, body, _ = call("GET", f"/cameras?court={urllib.parse.quote(court)}")
    cams = body.get("cameras", []) if status == 200 else []
    if not cams:
        raise SystemExit(f"Court {court}: no cameras ({status} {body}).")
    cam = cams[0]["short_name"]

    status, _, headers = call("GET", f"/replay?cam={cam}&seconds=30", raw=True)
    clip_id = headers.get("X-Clip-Id") or headers.get("x-clip-id")
    if status != 200 or not clip_id:
        raise SystemExit(f"Replay from {cam} failed: {status}, clip ID {clip_id!r}.")

    status, body, _ = call("POST", "/api/review/requests", {
        "clipId": clip_id, "court": court, "line": line or cam,
        "deviceId": "review_poke", "replace": replace,
    })
    if status == 200:
        print(f"Requested: {body['requestId']}  court {court}  line {body['line']}  clip {clip_id}")
    elif status == 409:
        print(f"Court {court} already has a request waiting "
              f"({body['detail'].get('requestId')}). Use --replace, or --clear.")
    else:
        print(f"Request failed: {status} {body}")


def main() -> None:
    global URL, TOKEN
    p = argparse.ArgumentParser(description="Make referee review requests for testing.")
    p.add_argument("court", nargs="?", help="court number, e.g. 1")
    p.add_argument("--line", default="", help="line name shown on the Review list")
    p.add_argument("--replace", action="store_true", help="replace the court's open request")
    p.add_argument("--list", action="store_true", help="show open requests")
    p.add_argument("--clear", action="store_true", help="cancel every open request")
    p.add_argument("--url", default=URL)
    p.add_argument("--token", default=None)
    a = p.parse_args()
    URL = a.url.rstrip("/")
    TOKEN = a.token if a.token is not None else read_token_from_env()

    if a.clear:
        clear_all()
    elif a.list:
        show_open()
    elif a.court:
        poke(a.court, a.line, a.replace)
    else:
        p.print_help()


if __name__ == "__main__":
    main()
