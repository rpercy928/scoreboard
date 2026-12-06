# test_app_routes.py
#
# Step 5, Mac-side route sweep. Loads the whole app in-process (FastAPI
# TestClient) and confirms:
#   1. every existing route still responds after the buffer wiring was added, and
#   2. the new /replay route is now served by the PyAV buffer endpoint (not the
#      retired bi_replay one, and not a 404).
#
# No camera and no network: the buffers aren't started here, so /replay returns
# 503 (not ready) or 401 (if PBE_API_TOKEN is set) — either proves the route is
# wired and reachable. A 404 would mean it never got included; a 500 would mean
# the old bi_replay handler answered.
#
# Run:  python3 test_app_routes.py
#
from fastapi.testclient import TestClient
from app import app

client = TestClient(app)
results = []
def check(name, cond):
    results.append(cond)
    print(f"  [{'ok  ' if cond else 'FAIL'}] {name}")

print("=== existing routes still respond ===")
check("TV page /court1",            client.get("/court1").status_code == 200)
check("GET score",                  client.get("/api/court1/score").status_code == 200)
check("GET ui",                     client.get("/api/court1/ui").status_code == 200)
check("GET kitchen-images",         client.get("/api/court1/kitchen-images").status_code == 200)
check("GET replay-video (return path)", client.get("/api/court1/replay-video").status_code == 200)
check("GET server-connection",      client.get("/api/server-connection").status_code == 200)

print("\n=== new /replay route wired (collision resolved) ===")
r = client.get("/replay", params={"cam": "C1NB", "seconds": 30})
check("/replay is registered (not 404)", r.status_code != 404)
check("/replay is the PyAV endpoint (503 not-ready or 401 auth, not 500)",
      r.status_code in (401, 503))

print("\n" + ("ALL PASS" if all(results) else "SOME FAILED"))
raise SystemExit(0 if all(results) else 1)
