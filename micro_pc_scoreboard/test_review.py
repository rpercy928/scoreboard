# test_review.py
#
# Pickleball Eye — step 3c: tests the referee review endpoints on a RUNNING
# server. It plays a replay station and two referees ("TestMike", "TestDave")
# and checks every rule. Run it from the server folder while the server runs execute the following in another terminal:
#
#     .venv/bin/python test_review.py
#
# Options:
#     --url http://192.168.4.23:8080   server address (default http://127.0.0.1:8080)
#     --token XXXX                     token (default: PBE_API_TOKEN from .env here)
#     --timers                         also test the 2-minute claim release and the
#                                      5-minute expiry (adds about 7.5 minutes)
#
# Uses courts 1 and 2 (the Mac mock courts). Before starting it cancels any
# open request on those two courts, so don't run it on a venue PC during play.
# Needs nothing beyond Python itself.
#
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "http://127.0.0.1:8080"
TOKEN = None
RUN_TIMERS = False
COURTS = ("court1", "court2")
MIKE, DAVE = "TestMike", "TestDave"

passed = 0
failed = 0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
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


def detail(resp) -> dict:
    """The error detail the server sends with a refusal."""
    d = resp.get("detail") if isinstance(resp, dict) else None
    return d if isinstance(d, dict) else {}


def check(name: str, cond: bool, info="") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}   {info}")


def section(title: str) -> None:
    print(f"\n{title}")


def new_request(clip: str, court: str, line: str, replace: bool = False):
    return call("POST", "/api/review/requests",
                {"clipId": clip, "court": court, "line": line,
                 "deviceId": "test-script", "replace": replace})


def status(rid: str) -> dict:
    return call("GET", f"/api/review/requests/{rid}")[1]


# ---------------------------------------------------------------------------
# The test
# ---------------------------------------------------------------------------
def main() -> int:
    global URL, TOKEN, RUN_TIMERS
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--url":
            URL = args[i + 1].rstrip("/")
        elif a == "--token":
            TOKEN = args[i + 1]
        elif a == "--timers":
            RUN_TIMERS = True
    if TOKEN is None:
        TOKEN = read_token_from_env()

    print(f"Testing referee review on {URL}  (token {'set' if TOKEN else 'NOT set'})")

    # -- can we reach it at all? -------------------------------------------
    try:
        code, _, _ = call("GET", "/api/review/requests")
    except Exception as e:
        print(f"\nCannot reach the server at {URL}: {e}\nIs it running? Right --url?")
        return 1
    if code in (401, 403):
        print(f"\nThe server refused the token ({code}). Check PBE_API_TOKEN in .env "
              f"or pass --token.")
        return 1
    if code == 404:
        print("\nThe server has no /api/review endpoints. Is the new app.py running, "
              "with review_api.py next to it?")
        return 1

    # -- start clean on the two test courts ---------------------------------
    _, lst, _ = call("GET", "/api/review/requests?courts=1-2")
    leftovers = lst["requests"] + lst["yours"]
    for r in leftovers:
        call("POST", f"/api/review/requests/{r['requestId']}/cancel")
    if leftovers:
        print(f"(cancelled {len(leftovers)} leftover request(s) on courts 1-2)")

    # -- get real clips the way an iPad does --------------------------------
    section("Setup: one camera clip per court, like a replay station")
    clips = {}
    for court in COURTS:
        code, cams, _ = call("GET", f"/cameras?court={court}")
        if code != 200 or not cams.get("cameras"):
            print(f"  No cameras on {court} ({code}). Is the server in mock mode "
                  f"(PBE_MOCK_CAMERAS=1)?")
            return 1
        cam = cams["cameras"][0]["short_name"]
        code, _, headers = call("GET", f"/replay?cam={cam}", raw=True)
        clip = headers.get("X-Clip-Id") or headers.get("x-clip-id")
        check(f"{court}: replay of {cam} returns a clip ID", code == 200 and bool(clip),
              f"status {code}")
        if not clip:
            return 1
        clips[court] = (clip, cams["cameras"][0]["position"])

    clip1, line1 = clips["court1"]
    clip2, line2 = clips["court2"]

    # -- replay station asks -------------------------------------------------
    section("Replay station asks for a ruling")
    code, a, _ = new_request(clip1, "court1", line1)
    check("request on court 1 created (pending)", code == 200 and a.get("status") == "pending", a)
    rid_a = a.get("requestId")
    code, r, _ = new_request(clip1, "court1", line1)
    check("second request on court 1 refused (court busy)",
          code == 409 and detail(r).get("error") == "court_busy", r)
    check("refusal names the waiting request", detail(r).get("requestId") == rid_a, r)
    code, r, _ = new_request("C9XX-0", "court9", "SA")
    check("request for a clip that isn't on the server refused", code == 404, r)

    # -- referees see it -------------------------------------------------------
    section("Referees check their courts")
    _, m, _ = call("GET", f"/api/review/requests?courts=1-2&referee={MIKE}")
    check("Mike (courts 1-2) sees it under REVIEWS",
          [x["requestId"] for x in m["requests"]] == [rid_a], m)
    _, d, _ = call("GET", f"/api/review/requests?courts=2&referee={DAVE}")
    check("Dave (court 2 only) does not see it", all(x["requestId"] != rid_a for x in d["requests"]), d)

    # -- claim ---------------------------------------------------------------
    section("Claim: first referee wins")
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/claim", {"referee": MIKE})
    check("Mike claims it", code == 200 and r.get("claimedBy") == MIKE, r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/claim", {"referee": DAVE})
    check("Dave is refused: taken by Mike",
          code == 409 and detail(r).get("claimedBy") == MIKE, r)
    check("replay station's status shows Mike reviewing",
          status(rid_a).get("claimedBy") == MIKE)
    _, m, _ = call("GET", f"/api/review/requests?courts=1-2&referee={MIKE}")
    check("for Mike it moved to YOURS", [x["requestId"] for x in m["yours"]] == [rid_a], m)
    _, d, _ = call("GET", f"/api/review/requests?courts=1-2&referee={DAVE}")
    check("Dave still sees it, marked as Mike's",
          any(x["requestId"] == rid_a and x["claimedBy"] == MIKE for x in d["requests"]), d)
    code, _, _ = call("GET", f"/clip/{clip1}", raw=True)
    check("referee can load the clip by ID", code == 200)

    # -- release ---------------------------------------------------------------
    section("Release")
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/release", {"referee": DAVE})
    check("Dave can't release Mike's request", code == 409, r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/release", {"referee": MIKE})
    check("Mike releases it: back to REVIEWS", code == 200 and r.get("status") == "pending", r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/claim", {"referee": DAVE})
    check("now Dave can claim it", code == 200 and r.get("claimedBy") == DAVE, r)

    # -- ruling ----------------------------------------------------------------
    section("Ruling")
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/ruling", {"referee": DAVE, "ruling": "maybe"})
    check("a ruling other than in/out/unknown is refused", code == 400, r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/ruling", {"referee": MIKE, "ruling": "in"})
    check("Mike can't rule Dave's request", code == 409, r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/ruling", {"referee": DAVE, "ruling": "out"})
    check("Dave rules OUT", code == 200 and r.get("ruling") == "out", r)
    s = status(rid_a)
    check("replay station sees OUT by Dave",
          s.get("status") == "ruled" and s.get("ruling") == "out" and s.get("ruledBy") == DAVE, s)
    code, r, _ = call("POST", f"/api/review/requests/{rid_a}/ruling", {"referee": DAVE, "ruling": "in"})
    check("ruling twice is refused", code == 410, r)
    _, m, _ = call("GET", f"/api/review/requests?courts=1-2&referee={MIKE}")
    check("ruled request is gone from every list",
          all(x["requestId"] != rid_a for x in m["requests"] + m["yours"]), m)

    # -- players cancel ----------------------------------------------------------
    section("Players cancel while a referee is reviewing")
    code, b, _ = new_request(clip1, "court1", line1)
    check("court 1 free again: new request", code == 200, b)
    rid_b = b.get("requestId")
    call("POST", f"/api/review/requests/{rid_b}/claim", {"referee": MIKE})
    code, r, _ = call("POST", f"/api/review/requests/{rid_b}/cancel")
    check("players cancel", code == 200 and r.get("status") == "cancelled", r)
    code, r, _ = call("POST", f"/api/review/requests/{rid_b}/ruling", {"referee": MIKE, "ruling": "in"})
    check("Mike's ruling is refused: Withdrawn by Court 1",
          code == 410 and detail(r).get("detail") == "Withdrawn by Court 1.", r)

    # -- replace -----------------------------------------------------------------
    section("Replace (for later: Replace it / Keep waiting)")
    code, c, _ = new_request(clip2, "court2", line2)
    rid_c = c.get("requestId")
    code, dd, _ = new_request(clip2, "court2", line2, replace=True)
    rid_d = dd.get("requestId")
    s = status(rid_c)
    check("replace cancels the waiting request",
          s.get("status") == "cancelled" and s.get("cancelReason") == "replaced", s)
    check("and creates the new one", code == 200 and dd.get("status") == "pending", dd)

    # -- clip protection ---------------------------------------------------------
    section("Clip under review is kept")
    _, cl, _ = call("GET", "/clips?format=json")
    check("the reviewed clip is still on the server",
          any(x["clipId"] == clip2 for x in cl.get("clips", [])))
    call("POST", f"/api/review/requests/{rid_d}/cancel")

    # -- timers (optional, slow) -------------------------------------------------
    if RUN_TIMERS:
        section("Timers (about 7.5 minutes)")
        code, e, _ = new_request(clip1, "court1", line1)
        rid_e = e.get("requestId")
        call("POST", f"/api/review/requests/{rid_e}/claim", {"referee": MIKE})
        print("  waiting 1:55 ...", flush=True); time.sleep(115)
        check("claim kept at 1:55", status(rid_e).get("status") == "claimed")
        print("  waiting to 2:10 ...", flush=True); time.sleep(15)
        check("claim released after 2:00 untouched", status(rid_e).get("status") == "pending")
        print("  waiting 4:55 more ...", flush=True); time.sleep(295)
        check("unclaimed request still waiting at 4:55", status(rid_e).get("status") == "pending")
        print("  waiting to 5:10 ...", flush=True); time.sleep(15)
        check("unclaimed request expired after 5:00", status(rid_e).get("status") == "expired")
    else:
        print("\n(timers skipped; add --timers to test the 2-minute release and 5-minute expiry)")

    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
