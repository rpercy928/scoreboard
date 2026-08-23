# replay_server.py
#
# Standalone step-4 server: runs the camera buffers and serves ONLY the /replay
# endpoint, so you can test it (Mac-as-client) before step 5 wires the route
# into the full app.py.
#
#   python3 replay_server.py
#   then open:  http://localhost:8080/replay?cam=C1NB&seconds=30
#
# Same buffers as pyav_buffer.py's supervisor (they start at boot, reconnect,
# log transitions). Ctrl-C to stop.
#
import os

import uvicorn
from fastapi import FastAPI

from camera_config import load_cameras, CameraConfigError
from pyav_buffer import CameraBufferManager, configure_transition_log
from buffer_api import make_buffer_router

try:
    cfg = load_cameras()
except CameraConfigError as e:
    raise SystemExit(f"Config problem:\n{e}")

configure_transition_log("pbeye_state.log")
manager = CameraBufferManager(cfg)

app = FastAPI(title="Pickleball Eye — replay endpoint (step 4 standalone)")
app.include_router(make_buffer_router(manager.get))   # PBE_API_TOKEN from env


@app.on_event("startup")
def _startup():
    manager.start_all()


@app.on_event("shutdown")
def _shutdown():
    manager.stop_all()


if __name__ == "__main__":
    port = int(os.environ.get("PBEYE_PORT", "8080"))
    cams = ", ".join(b.cam.short_name for b in manager.buffers)
    print(f"Replay server up on http://localhost:{port}")
    print(f"  cameras: {cams}")
    print(f"  try:     http://localhost:{port}/replay?cam={manager.buffers[0].cam.short_name}&seconds=30"
          if manager.buffers else "  (no enabled cameras)")
    uvicorn.run(app, host="0.0.0.0", port=port)
