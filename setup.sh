#!/usr/bin/env bash
# PodBridge setup for macOS and Linux: Python env for the app + a local Downtify install.
# Needs: uv (https://docs.astral.sh/uv/), git, ffmpeg and Deno on PATH, Node.js (optional, for Downtify's web UI).
# Re-run any time to update Downtify.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
home_="${PODBRIDGE_HOME:-$HOME/PodBridge}"
dt="$home_/downtify"
venv="$home_/venv"
tag="3.14.0"

for tool in uv git ffmpeg; do
    command -v "$tool" >/dev/null || { echo "ERROR: $tool is not installed or not on PATH (macOS: brew install uv git ffmpeg deno node)" >&2; exit 1; }
done
# yt-dlp needs a JavaScript runtime to decode YouTube's audio links; without Deno, downloads fail.
command -v deno >/dev/null || { echo "ERROR: deno is not installed or not on PATH (needed for YouTube downloads). See https://deno.com/" >&2; exit 1; }

echo "== PodBridge app environment"
mkdir -p "$home_"
[ -d "$venv" ] || uv venv --python 3.13 "$venv"
uv pip install --python "$venv" -r "$here/requirements.txt"

# Pinned to a release: Downtify's main branch is sometimes broken between releases.
echo "== Downtify $tag ($dt)"
if [ ! -d "$dt/.git" ]; then
    git clone --depth 1 --branch "$tag" https://github.com/henriquesebastiao/downtify.git "$dt"
else
    git -C "$dt" fetch --depth 1 origin tag "$tag"
    git -C "$dt" -c advice.detachedHead=false checkout "$tag"
fi
cd "$dt"
[ -d .venv ] || uv venv --python 3.13 .venv
uv pip install --python .venv -r requirements.txt
# YouTube changes often and older yt-dlp releases stop working; keep it current.
uv pip install --python .venv -U yt-dlp
if command -v npm >/dev/null; then
    (cd frontend && npm ci --no-audit --no-fund && npx vite build)
else
    echo "WARNING: Node.js not found: Downtify's own web UI won't be built (PodBridge still works)." >&2
fi

echo
echo "Done. Start PodBridge with:  $venv/bin/python -m podbridge"
echo "(from $here)"
