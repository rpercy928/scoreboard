# test_cameras_api.py
#
# Step 3 verification. Run it and read the output:
#
#     python test_cameras_api.py
#
# No server, no camera, no network. It builds the /cameras route in-process and
# compares what the endpoint returns against what camera_config.py loaded from
# camerasConfig.json — so the test's expectations come from your real config,
# not from values copied into this file (which would drift).
#
# Also works under pytest if you'd rather:  pytest test_cameras_api.py
#
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient

from camera_config import load_cameras, CameraConfigError
from cameras_api import make_cameras_router, normalize_court, select_court_cameras

TOKEN = "test-token"


def _client(token: str = TOKEN) -> tuple[TestClient, list]:
    cfg = load_cameras()
    app = FastAPI()
    app.include_router(make_cameras_router(lambda: cfg.cameras, token=token))
    return TestClient(app), cfg.cameras


def _auth(token: str = TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------
def test_matches_config_for_every_court():
    """For each court in the config, the endpoint returns exactly the enabled
    cameras of that court, in config order, with both names."""
    client, cameras = _client()
    courts = sorted({c.court for c in cameras})
    assert courts, "config has no cameras"

    for court in courts:
        expected = [c for c in select_court_cameras(cameras, court)]
        r = client.get(f"/cameras?court={court}", headers=_auth())
        assert r.status_code == 200, f"{court}: got {r.status_code} {r.text}"
        body = r.json()

        assert body["court"] == court
        got = body["cameras"]
        assert len(got) == len(expected), (
            f"{court}: endpoint returned {len(got)} cameras, config has {len(expected)}"
        )
        for g, e in zip(got, expected):
            assert g["short_name"] == e.short_name, f"{court}: {g} != {e.short_name}"
            assert g["long_name"] == e.long_name, f"{court}: {g} != {e.long_name}"


def test_court_number_forms_are_equivalent():
    """'1', 'court1', 'Court 1' all resolve to the same court."""
    client, cameras = _client()
    court = sorted({c.court for c in cameras})[0]          # e.g. 'court1'
    num = normalize_court(court)                            # e.g. '1'

    bodies = []
    for form in (num, f"court{num}", f"Court {num}"):
        r = client.get(f"/cameras?court={form}", headers=_auth())
        assert r.status_code == 200, f"form {form!r}: {r.status_code}"
        bodies.append(r.json())
    assert bodies[0] == bodies[1] == bodies[2], "court forms disagree"


def test_disabled_cameras_are_omitted():
    """A camera with enabled:false never appears in the response."""
    client, cameras = _client()
    disabled = [c for c in cameras if not c.enabled]
    if not disabled:
        return                                              # nothing to check
    for cam in disabled:
        r = client.get(f"/cameras?court={cam.court}", headers=_auth())
        if r.status_code == 404:
            continue                                        # whole court disabled
        names = [c["short_name"] for c in r.json()["cameras"]]
        assert cam.short_name not in names, f"{cam.short_name} is disabled but was returned"


def test_unknown_court_is_404():
    client, _ = _client()
    r = client.get("/cameras?court=99", headers=_auth())
    assert r.status_code == 404, f"expected 404, got {r.status_code}"


def test_missing_court_is_422():
    """court is required — FastAPI rejects the request before our code runs."""
    client, _ = _client()
    r = client.get("/cameras", headers=_auth())
    assert r.status_code == 422, f"expected 422, got {r.status_code}"


def test_token_gate():
    client, cameras = _client()
    court = sorted({c.court for c in cameras})[0]
    assert client.get(f"/cameras?court={court}").status_code == 401           # no header
    assert client.get(f"/cameras?court={court}",
                      headers=_auth("wrong")).status_code == 403              # bad token


def test_open_when_no_token_configured():
    """Empty token = open gate, same rule as /replay."""
    client, cameras = _client(token="")
    court = sorted({c.court for c in cameras})[0]
    assert client.get(f"/cameras?court={court}").status_code == 200


# ---------------------------------------------------------------------------
# Click-to-run
# ---------------------------------------------------------------------------
CHECKS = [
    ("endpoint matches camerasConfig.json for every court", test_matches_config_for_every_court),
    ("'1' / 'court1' / 'Court 1' are equivalent",           test_court_number_forms_are_equivalent),
    ("disabled cameras are omitted",                        test_disabled_cameras_are_omitted),
    ("unknown court -> 404",                                test_unknown_court_is_404),
    ("missing court -> 422",                                test_missing_court_is_422),
    ("token gate: 401 without, 403 with wrong",             test_token_gate),
    ("no token configured -> open",                         test_open_when_no_token_configured),
]


def main() -> int:
    try:
        cfg = load_cameras()
    except CameraConfigError as e:
        print("Cannot test — the camera configuration has a problem:\n")
        print(e)
        return 1

    print("Step 3 — /cameras endpoint\n")
    print(f"  config: {len(cfg.cameras)} camera(s) across "
          f"{len({c.court for c in cfg.cameras})} court(s)")
    for c in cfg.cameras:
        state = "" if c.enabled else "   [disabled]"
        print(f"    {c.court:8s} {c.short_name:6s} {c.long_name}{state}")
    print()

    failed = 0
    for name, check in CHECKS:
        try:
            check()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}\n          {e}")
        except Exception as e:                              # noqa: BLE001
            failed += 1
            print(f"  ERROR {name}\n          {type(e).__name__}: {e}")

    print()
    if failed:
        print(f"{failed} of {len(CHECKS)} checks failed.")
        return 1

    print(f"All {len(CHECKS)} checks passed. The endpoint agrees with camerasConfig.json.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
