# mock_buffer.py
#
# Pickleball Eye — mock cameras for development and customer demos.
#
# Stands in for pyav_buffer.CameraBufferManager when PBE_MOCK_CAMERAS=1 is set
# in .env. Instead of reading a camera, a replay request returns a video file
# from the mock_clips folder. Everything above the buffers (/replay, /cameras,
# saved clips, Highlight Clip) runs unchanged, and the iPad cannot tell the
# difference.
#
# Which file a camera gets:
#   1. mock_clips/<short_name>.mov if it exists (e.g. mock_clips/C1SA1.mov)
#   2. otherwise one of the other .mov files in the folder. The choice is fixed
#      per camera, so a camera always shows the same clip.
#
# The file is served whole: it is not trimmed to the requested length, so use
# clips of about 30 seconds. Only .mov files are used, to match the real
# replay output (video/quicktime).
#
# The one switch is PBE_MOCK_CAMERAS=1 in .env. app.py then loads the camera
# list from camerasConfig.mock.json (MOCK_CONFIG_PATH below) instead of
# camerasConfig.json, and needs no camera login. No camera is contacted.
#
import os
import time
from pathlib import Path
from typing import List, Optional, Tuple

from camera_config import Camera, CameraSet

MOCK_CLIP_DIR = Path(os.getenv("PBE_MOCK_CLIP_DIR", "mock_clips"))
MOCK_CONFIG_PATH = Path("camerasConfig.mock.json")


def _clip_files() -> List[Path]:
    """The .mov files in the mock folder, sorted by name. Hidden files and
    macOS '._' copies are skipped."""
    if not MOCK_CLIP_DIR.is_dir():
        return []
    return sorted(
        p for p in MOCK_CLIP_DIR.iterdir()
        if p.is_file() and p.suffix.lower() == ".mov" and not p.name.startswith(".")
    )


def _pick_file(short_name: str, files: List[Path]) -> Optional[Path]:
    """The clip for this camera: its own named file, else a fixed choice from
    the others. The same camera always gets the same file."""
    if not files:
        return None
    for p in files:
        if p.stem.upper() == short_name.upper():
            return p
    # Fixed choice from the camera name (not Python's hash(), which changes
    # between runs).
    index = sum(ord(ch) for ch in short_name) % len(files)
    return files[index]


class MockCameraBuffer:
    """Same interface the server uses on a real CameraBuffer: cam, is_ready,
    status(), grab_bytes(), start(), stop()."""

    def __init__(self, cam: Camera, buffer_seconds: float, replay_seconds: float):
        self.cam = cam
        self.buffer_seconds = float(buffer_seconds)
        self.replay_seconds = float(replay_seconds)
        self._started = time.monotonic()

    # -- lifecycle (nothing to run) ----------------------------------------
    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    # -- which file --------------------------------------------------------
    def clip_path(self) -> Optional[Path]:
        return _pick_file(self.cam.short_name, _clip_files())

    # -- interface used by buffer_api and app.py ----------------------------
    @property
    def is_ready(self) -> bool:
        return self.clip_path() is not None

    def status(self) -> dict:
        path = self.clip_path()
        return {
            "short_name": self.cam.short_name,
            "long_name": self.cam.long_name,
            "court": self.cam.court,
            "state": "up" if path else "down",
            "age": 0.0,
            "reconnects": 0,
            "in_state": time.monotonic() - self._started,
            "error": "" if path else f"no .mov files in '{MOCK_CLIP_DIR}'",
        }

    def grab_bytes(self, replay_seconds: Optional[float] = None
                   ) -> Tuple[bytes, float, float]:
        """Returns (mov_bytes, start, end) like the real buffer. The file is
        read fresh each time, so clips can be swapped while the server runs."""
        path = self.clip_path()
        if path is None:
            raise RuntimeError(f"mock: no .mov files in '{MOCK_CLIP_DIR}'.")
        data = path.read_bytes()
        want = self.replay_seconds if replay_seconds is None else float(replay_seconds)
        end = time.monotonic()
        return data, end - want, end


class MockCameraBufferManager:
    """Same interface as pyav_buffer.CameraBufferManager: buffers, start_all(),
    stop_all(), status_all(), get()."""

    def __init__(self, cfg: CameraSet, **_ignored):
        self.buffers: List[MockCameraBuffer] = [
            MockCameraBuffer(c, cfg.buffer_seconds, cfg.replay_seconds)
            for c in cfg.cameras if c.enabled
        ]
        self._report()

    def _report(self) -> None:
        files = _clip_files()
        if not files:
            print(f"[mock] WARNING: no .mov files in '{MOCK_CLIP_DIR.resolve()}'. "
                  f"Every replay will return 503 until clips are added.")
            return
        print(f"[mock] {len(files)} clip(s) in '{MOCK_CLIP_DIR.resolve()}'")
        for b in self.buffers:
            print(f"[mock]   {b.cam.short_name:7} -> {b.clip_path().name}")

    def start_all(self) -> None:
        for b in self.buffers:
            b.start()

    def stop_all(self) -> None:
        for b in self.buffers:
            b.stop()

    def status_all(self) -> List[dict]:
        return [b.status() for b in self.buffers]

    def get(self, short_name: str) -> Optional[MockCameraBuffer]:
        for b in self.buffers:
            if b.cam.short_name == short_name:
                return b
        return None
