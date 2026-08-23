# test_state.py
#
# METHOD 1 — testing the pure state-decision function.
#
# next_state(streaming_fresh, seconds_since_good, down_after) is a plain
# function: give it three facts, it returns the state the camera should be in.
# No camera, no network, no threads, no waiting — so we can check every
# transition instantly by just calling it with different numbers.
#
# Run it:   python3 test_state.py
#
from pyav_buffer import next_state, CamState

# Each row is:  (streaming_fresh, seconds_since_good, down_after) -> expected
# Read them as little scenarios:
CASES = [
    # fresh packets are arriving -> always UP, no matter the history
    (True,    0.0, 150,  CamState.UP),
    (True,  999.0, 150,  CamState.UP),

    # no fresh data, but still under the down gate -> keep trying (RECONNECTING)
    (False,   1.0, 150,  CamState.RECONNECTING),
    (False,  20.0, 150,  CamState.RECONNECTING),
    (False, 149.9, 150,  CamState.RECONNECTING),

    # no fresh data past the gate -> CONFIRMED DOWN
    (False, 150.0, 150,  CamState.DOWN),
    (False, 600.0, 150,  CamState.DOWN),

    # the gate is a parameter, so a 20s test gate behaves the same way
    (False,  19.0,  20,  CamState.RECONNECTING),
    (False,  20.0,  20,  CamState.DOWN),
]

failures = 0
for fresh, since_good, gate, expected in CASES:
    got = next_state(fresh, since_good, gate)
    ok = (got == expected)
    if not ok:
        failures += 1
    mark = "ok  " if ok else "FAIL"
    print(f"[{mark}] fresh={str(fresh):5}  since_good={since_good:6}s  "
          f"gate={gate:3}  ->  {got.value:12}  (expected {expected.value})")

print()
if failures == 0:
    print(f"PASS — all {len(CASES)} cases correct.")
    raise SystemExit(0)
else:
    print(f"FAIL — {failures} of {len(CASES)} cases wrong.")
    raise SystemExit(1)
