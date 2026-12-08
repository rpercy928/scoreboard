# test_evidence.py
#
# Pickleball Eye - step E1: tests referee review evidence on a RUNNING
# server. Plays a replay station and a referee ("TestMike"), sends a ruling
# that promises a ping-pong and a still, uploads both, and checks the replay
# station's status check and the downloads. Run from the server folder while
# the server runs:
#
#     .venv/bin/python test_evidence.py
#
# Options:  --url http://192.168.4.23:8080   --token XXXX
# Uses court 1 and cancels any open request there first, so don't run it on
# a venue PC during play. Needs nothing beyond Python itself.
#
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = "http://127.0.0.1:8080"
TOKEN = ""
MIKE, DAVE = "TestMike", "TestDave"
passed = failed = 0


def read_token_from_env() -> str:
    env = Path(".env")
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("PBE_API_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def call(method, path, body=None, raw_body=None, auth=True, raw=False):
    data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(URL + path, data=data, method=method)
    if auth and TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if raw_body is not None:
        req.add_header("Content-Type", "application/octet-stream")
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


def check(name, cond, info=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {info}")


def ev_path(rid, kind, referee=MIKE, zoom=None):
    q = {"kind": kind, "referee": referee}
    if zoom is not None:
        q["zoom"] = json.dumps(zoom)
    return f"/api/review/requests/{rid}/evidence?" + urllib.parse.urlencode(q)


def main():
    global URL, TOKEN
    args = sys.argv[1:]
    if "--url" in args:
        URL = args[args.index("--url") + 1].rstrip("/")
    TOKEN = args[args.index("--token") + 1] if "--token" in args else read_token_from_env()

    # Clean slate on court 1.
    _, body, _ = call("GET", "/api/review/requests?courts=1")
    for r in (body or {}).get("requests", []) + (body or {}).get("yours", []):
        call("POST", f"/api/review/requests/{r['requestId']}/cancel", {})

    print("Setup: a clip and a request on court 1")
    _, cams, _ = call("GET", "/cameras?court=1")
    cam = cams["cameras"][0]["short_name"]
    st, _, hdr = call("GET", f"/replay?cam={cam}&seconds=30", raw=True)
    clip_id = hdr.get("X-Clip-Id") or hdr.get("x-clip-id")
    check("replay gives a clip ID", st == 200 and bool(clip_id), st)
    st, req, _ = call("POST", "/api/review/requests",
                      {"clipId": clip_id, "court": "1", "line": "SA1", "deviceId": "test"})
    rid = req["requestId"]
    check("request created", st == 200)

    print("Evidence before the ruling is refused")
    st, _, _ = call("POST", ev_path(rid, "still"), raw_body=b"\xff\xd8 fake jpg")
    check("upload before ruling -> 409", st == 409, st)

    call("POST", f"/api/review/requests/{rid}/claim", {"referee": MIKE})
    st, body, _ = call("POST", f"/api/review/requests/{rid}/ruling",
                       {"referee": MIKE, "ruling": "out", "evidence": ["pingpong", "still", "bogus"]})
    check("ruling with evidence list", st == 200 and body["evidenceExpected"] == ["pingpong", "still"],
          body)
    st, body, _ = call("GET", f"/api/review/requests/{rid}")
    check("status: expected both, none arrived yet",
          body["evidenceExpected"] == ["pingpong", "still"] and body["evidence"] == {}, body)

    print("Refusals")
    st, _, _ = call("POST", ev_path(rid, "still", referee=DAVE), raw_body=b"x")
    check("another referee -> 403", st == 403, st)
    st, _, _ = call("POST", ev_path(rid, "movie"), raw_body=b"x")
    check("bad kind -> 400", st == 400, st)
    st, _, _ = call("POST", ev_path(rid, "still"), raw_body=b"")
    check("empty file -> 400", st == 400, st)
    st, _, _ = call("POST", f"/api/review/requests/{rid}/evidence?kind=pingpong&referee={MIKE}&zoom=nope",
                    raw_body=b"x")
    check("bad zoom -> 400", st == 400, st)
    st, _, _ = call("POST", ev_path(rid, "still"), raw_body=b"x", auth=False)
    check("no token -> 401", st == 401 or not TOKEN, st)

    print("Uploads")
    still = b"\xff\xd8\xff\xe0" + b"S" * 2000
    pong = b"\x00\x00\x00\x18ftypqt  " + b"P" * 50000
    zoom = {"scale": 3.2, "offsetX": -120.5, "offsetY": 40.0}
    st, body, _ = call("POST", ev_path(rid, "still"), raw_body=still)
    check("still uploaded", st == 200 and "still" in body["evidence"], body)
    st, body, _ = call("POST", ev_path(rid, "pingpong", zoom=zoom), raw_body=pong)
    check("ping-pong uploaded", st == 200 and "pingpong" in body["evidence"], body)

    st, body, _ = call("GET", f"/api/review/requests/{rid}")
    ev = body.get("evidence", {})
    check("status: both links", set(ev) == {"pingpong", "still"}, ev)
    check("status: ping-pong carries the zoom", ev.get("pingpong", {}).get("zoom") == zoom, ev)
    check("status: still has no zoom", "zoom" not in ev.get("still", {}), ev)

    print("Downloads")
    st, data, hdr = call("GET", ev["still"]["url"], raw=True)
    check("still download (Bearer)", st == 200 and data == still, st)
    st, data, hdr = call("GET", ev["pingpong"]["url"] + f"?token={urllib.parse.quote(TOKEN)}",
                         auth=False, raw=True)
    check("ping-pong download (?token=)", st == 200 and data == pong, st)
    check("ping-pong is served as video", "video/quicktime" in hdr.get("content-type", hdr.get("Content-Type", "")), hdr)
    st, _, _ = call("GET", "/api/review/evidence/..%2Fapp.py", raw=True)
    check("odd file name -> 404", st == 404, st)
    st, _, _ = call("GET", ev["still"]["url"], auth=False, raw=True)
    check("download without token refused", st in (401, 403) or not TOKEN, st)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
