# PodBridge setup: Python env for the app + a local Downtify install.
# Needs: uv (https://docs.astral.sh/uv/), git, ffmpeg and Deno on PATH, Node.js (for Downtify's web UI).
# Re-run any time to update Downtify.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$home_ = if ($env:PODBRIDGE_HOME) { $env:PODBRIDGE_HOME } else { Join-Path $env:USERPROFILE "PodBridge" }
$dt = Join-Path $home_ "downtify"

foreach ($tool in "uv", "git", "ffmpeg") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not installed or not on PATH" }
}
# yt-dlp needs a JavaScript runtime to decode YouTube's audio links; without Deno, downloads fail with
# "Requested format is not available". (Node.js isn't picked up by default.)
if (-not (Get-Command deno -ErrorAction SilentlyContinue)) {
    throw "deno is not installed or not on PATH (needed for YouTube downloads). Install it with: winget install DenoLand.Deno   (or: scoop install deno)"
}

Write-Host "== PodBridge app environment"
# The venv lives at a short path: Pillow's DLLs fail to load from very long paths.
$venv = Join-Path $home_ "venv"
if (-not (Test-Path $venv)) { uv venv --python 3.13 $venv }
uv pip install --python $venv -r (Join-Path $here "requirements.txt")

# Pinned to a release: Downtify's main branch is sometimes broken between releases.
# To upgrade, change the tag and re-run this script.
$downtifyTag = "3.14.0"
Write-Host "== Downtify $downtifyTag ($dt)"
New-Item -ItemType Directory -Force $home_ | Out-Null
if (-not (Test-Path (Join-Path $dt ".git"))) {
    git -c core.longpaths=true clone --depth 1 --branch $downtifyTag https://github.com/henriquesebastiao/downtify.git $dt
} else {
    git -C $dt fetch --depth 1 origin tag $downtifyTag
    git -C $dt -c advice.detachedHead=false checkout $downtifyTag
}
Push-Location $dt
if (-not (Test-Path .venv)) { uv venv --python 3.13 .venv }
uv pip install --python .venv -r requirements.txt
# YouTube changes often and older yt-dlp releases stop working; keep it current.
uv pip install --python .venv -U yt-dlp
if (Get-Command npm -ErrorAction SilentlyContinue) {
    Push-Location frontend
    npm ci --no-audit --no-fund
    npx vite build
    Pop-Location
} else {
    Write-Warning "Node.js not found: Downtify's own web UI won't be built (PodBridge still works)."
}
Pop-Location

Write-Host "`nDone. Start PodBridge by double-clicking PodBridge.vbs."
