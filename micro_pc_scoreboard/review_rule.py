# review_rule.py
#
# Pickleball Eye - step 6 test helper. Stands in for a referee (the referee
# iPad can't rule until step 7). Run it from the server folder while the
# server runs:
#
#     .venv/bin/python review_rule.py 1 --claim        claim court 1's request
#     .venv/bin/python review_rule.py 1 in             rule IN  (claims first)
#     .venv/bin/python review_rule.py 1 out            rule OUT
#     .venv/bin/python review_rule.py 1 unknown        rule UNKNOWN
#     .venv/bin/python review_rule.py 1 --release      give the claim back
#
# Options:
#     --ref NAME                       referee name (default TestRef)
#     --url http://192.168.4.23:8080   server address (default http://127.0.0.1:8080)
#     --token XXXX                     token (default: PBE_API_TOKEN from .env here)
#
# Needs nothing beyond Python itself.
#
import argparse
import json
import urllib.error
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


def call(method: str, path: str, body: dict = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(URL + path, data=data, method=method)
    if TOKEN:
        req.add_header("Authorization", f"Bearer {TOKEN}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except urllib.error.URLError as e:
        raise SystemExit(f"Cannot reach {URL}: {e.reason}. Is the server running?")


def find_request(court: str, ref: str) -> dict:
    status, body = call("GET", f"/api/review/requests?courts={court}&referee={ref}")
    if status != 200:
        raise SystemExit(f"List failed: {status} {body}")
    rows = body.get("yours", []) + body.get("requests", [])
    if not rows:
        raise SystemExit(f"No open request on court {court}.")
    return rows[0]


def main() -> None:
    global URL, TOKEN
    p = argparse.ArgumentParser(description="Act as a referee for testing.")
    p.add_argument("court", help="court number, e.g. 1")
    p.add_argument("ruling", nargs="?", choices=["in", "out", "unknown"])
    p.add_argument("--claim", action="store_true", help="claim only")
    p.add_argument("--release", action="store_true", help="release the claim")
    p.add_argument("--ref", default="TestRef")
    p.add_argument("--url", default=URL)
    p.add_argument("--token", default=None)
    a = p.parse_args()
    URL = a.url.rstrip("/")
    TOKEN = a.token if a.token is not None else read_token_from_env()

    r = find_request(a.court, a.ref)
    rid = r["requestId"]
    print(f"Request {rid}: court {r['court']}, line {r['line'] or '-'}, "
          f"{'claimed by ' + r['claimedBy'] if r.get('claimedBy') else 'waiting'}")

    if a.release:
        status, body = call("POST", f"/api/review/requests/{rid}/release", {"referee": a.ref})
        print("Released." if status == 200 else f"Release refused: {status} {body}")
        return

    status, body = call("POST", f"/api/review/requests/{rid}/claim", {"referee": a.ref})
    if status != 200:
        raise SystemExit(f"Claim refused: {status} {body}")
    print(f"Claimed by Ref {a.ref}.")
    if a.claim or not a.ruling:
        return

    status, body = call("POST", f"/api/review/requests/{rid}/ruling",
                        {"referee": a.ref, "ruling": a.ruling})
    print(f"Ruled {a.ruling.upper()}." if status == 200 else f"Ruling refused: {status} {body}")


if __name__ == "__main__":
    main()
