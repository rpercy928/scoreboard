# grab_one_frame.py
#
# STEP 2b — connect to the camera with PyAV, decode ONE frame, save it as a JPG.
#
# This is the smallest possible proof that PyAV can open the RTSP stream and
# turn it into a picture (the same thing VLC just did, but from our code).
# It does NOT buffer anything yet — that's 2c.
#
# Run it:
#     python grab_one_frame.py
#
# Success = a file 'frame_C1NB.jpg' appears; open it and you see the court.
#
import sys
import av
from camera_config import load_cameras, CameraConfigError


# How long to wait for the stream to open before giving up (seconds).
OPEN_TIMEOUT = 10


def _save_jpeg_with_pyav(frame, out_path: str) -> None:
    """Encode a single decoded frame to a JPG file using PyAV/ffmpeg only
    (no Pillow). Used as a fallback if Pillow isn't installed."""
    # An MJPEG stream with one frame is effectively a JPEG file.
    with av.open(out_path, mode="w", format="mjpeg") as out:
        stream = out.add_stream("mjpeg", rate=1)
        stream.width = frame.width
        stream.height = frame.height
        stream.pix_fmt = "yuvj420p"  # JPEG-compatible pixel format
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):  # flush
            out.mux(packet)


def grab_first_frame(camera) -> str:
    """Open the camera's RTSP stream, decode one frame, save it as a JPG.
    Returns the output filename."""
    out_path = f"frame_{camera.short_name}.jpg"

    print(f"Connecting to {camera.short_name} at {camera.rtsp_url_safe} ...")

    # options passed to ffmpeg under the hood:
    #   rtsp_transport=tcp  -> use TCP for RTSP (more reliable than UDP,
    #                          avoids dropped/corrupt packets on Wi-Fi)
    #   stimeout            -> socket timeout in MICROseconds (ffmpeg's unit)
    options = {
        "rtsp_transport": "tcp",
        "stimeout": str(OPEN_TIMEOUT * 1_000_000),
    }

    # av.open() establishes the connection. The 'with' ensures it's closed.
    with av.open(camera.rtsp_url, options=options) as container:
        # Find the video stream (a camera may also carry audio/metadata).
        video = container.streams.video[0]
        print(f"  Connected. Video stream: "
              f"{video.codec_context.name} "
              f"{video.codec_context.width}x{video.codec_context.height}")

        # decode() yields decoded frames one at a time. We want just the first.
        for frame in container.decode(video):
            # Save the frame as a JPG. Prefer Pillow if available; otherwise
            # encode the JPG with PyAV/ffmpeg directly so we don't hard-depend
            # on Pillow being installed.
            try:
                img = frame.to_image()          # needs Pillow
                img.save(out_path, "JPEG", quality=90)
            except ModuleNotFoundError:
                _save_jpeg_with_pyav(frame, out_path)
            print(f"  Saved first frame -> {out_path}")
            return out_path

    # If we get here, the stream opened but produced no frames.
    raise RuntimeError("Stream opened but no video frame was decoded.")


def main() -> int:
    try:
        cfg = load_cameras()
    except CameraConfigError as e:
        print("Config problem:\n")
        print(e)
        return 1

    # Use the first enabled camera (we only have one right now).
    enabled = [c for c in cfg.cameras if c.enabled]
    if not enabled:
        print("No enabled cameras in the config.")
        return 1
    camera = enabled[0]

    try:
        grab_first_frame(camera)
    except av.FFmpegError as e:
        # PyAV/ffmpeg-level errors: bad URL, auth failure, timeout, etc.
        # (Older PyAV called this av.AVError; newer versions use FFmpegError.)
        print(f"\nCould not read from the camera: {e}")
        print("Things to check:")
        print("  - Does the same URL play in VLC right now?")
        print("  - Is the camera still powered and at this IP?")
        print("  - Username/password correct in cameraAccess.env?")
        return 2
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        return 2

    print("\nStep 2b OK: PyAV connected and saved one frame. "
          "Open the JPG to confirm you see the court.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
