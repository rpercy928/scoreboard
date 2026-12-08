#!/bin/bash
# StartMockServer.command
#
# Pickleball Eye: start the server on the Mac with mock cameras.
# Double-click in Finder; it opens Terminal and runs the server.
# Keep this file in the server folder, next to app.py.
# Close the Terminal window (or press Ctrl+C) to stop the server.
#
# Mac only. Never copy this to the venue PC: it forces mock cameras.

cd "$(dirname "$0")" || exit 1

if [ ! -x .venv/bin/python ]; then
    echo "No .venv here. Run this from the server folder."
    read -n 1 -s -r -p "Press any key to close."
    exit 1
fi

export PBE_MOCK_CAMERAS=1

# caffeinate keeps the Mac awake while the server runs.
caffeinate -i .venv/bin/python -m uvicorn app:app --host 0.0.0.0 --port 8080

echo
read -n 1 -s -r -p "Server stopped. Press any key to close."
