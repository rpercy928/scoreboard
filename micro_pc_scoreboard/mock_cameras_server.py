#!/usr/bin/env python3
"""
Pickleball Eye - stand-in camera-list server for testing the Select Camera
court drawing away from the facility. Runs on the MacBook with plain Python;
nothing to install.

It answers ONLY the camera list (/cameras?court=N) with the same names and
positions as the venue PC. Replays, highlight clips and downloads will not
work against it; that is expected. Use it only to check where the buttons
land for each "Where is this iPad?" choice.

Run:   python3 mock_cameras_server.py
Stop:  Control+C
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 8080

# Same cameras as the venue camerasConfig.json (C1OH is disabled there).
CAMERAS = {
    "1": [("C1BN", "Court1 North Baseline", "B1"),
          ("C1BS", "Court1 South Baseline", "B2"),
          ("C1EN", "Court1 East Sideline North end", "SA1"),
          ("C1WN", "Court1 West Sideline North end", "SB1"),
          ("C1ES", "Court1 East Sideline South end", "SA2"),
          ("C1WS", "Court1 West Sideline South end", "SB2")],
    "3": [("C3BN", "Court3 North Baseline", "B1"),
          ("C3BS", "Court3 South Baseline", "B2"),
          ("C3EN", "Court3 East Sideline North end", "SA1"),
          ("C3WN", "Court3 West Sideline North end", "SB1"),
          ("C3ES", "Court3 East Sideline South end", "SA2"),
          ("C3WS", "Court3 West Sideline South end", "SB2"),
          ("C3OH", "Court3 Overhead", "OH")],
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path != "/cameras":
            self.send_error(404, "Stand-in server: only /cameras is available")
            return
        court_arg = (parse_qs(url.query).get("court") or [""])[0]
        digits = "".join(ch for ch in court_arg if ch.isdigit())
        cams = CAMERAS.get(digits)
        if cams is None:
            self.send_error(404, f"No cameras for court '{court_arg}'")
            return
        body = json.dumps({
            "court": f"court{digits}",
            "cameras": [{"short_name": s, "long_name": l, "position": p}
                        for s, l, p in cams],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[stand-in] " + fmt % args)


if __name__ == "__main__":
    print(f"Stand-in camera list on port {PORT}. Control+C to stop.")
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
