#!/usr/bin/env bash
# Starts PodBridge on macOS / Linux (double-click in Finder, or run it). Close the window or press Ctrl-C to quit.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
home_="${PODBRIDGE_HOME:-$HOME/PodBridge}"
py="$home_/venv/bin/python"
if [ ! -x "$py" ]; then
    echo "PodBridge isn't set up yet. Run ./setup.sh in this folder first (it needs uv, git, ffmpeg and deno)."
    read -r -p "Press Return to close." _
    exit 1
fi
cd "$here" && exec "$py" -m podbridge "$@"