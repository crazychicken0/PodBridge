@echo off
rem PodBridge setup: Python env for the app + a local Downtify install.
rem Needs: uv (https://docs.astral.sh/uv/), git, ffmpeg and Deno on PATH, Node.js (optional, for Downtify's web UI).
rem Re-run any time to update Downtify.
setlocal EnableExtensions
set "HERE=%~dp0"
if defined PODBRIDGE_HOME (set "PBHOME=%PODBRIDGE_HOME%") else (set "PBHOME=%USERPROFILE%\PodBridge")
set "DT=%PBHOME%\downtify"
set "VENV=%PBHOME%\venv"
set "DTTAG=3.14.0"

for %%T in (uv git ffmpeg) do (
    where %%T >nul 2>nul
    if errorlevel 1 (
        echo ERROR: %%T is not installed or not on PATH.
        echo If you did install it: close this window and open setup.bat again ^(PATH is only read when a program starts^),
        echo and check that typing "where %%T" in a new Command Prompt finds it. If it does not, the folder
        echo containing %%T.exe ^(for ffmpeg, its "bin" folder^) still has to be added to PATH.
        echo Easy installs: winget install astral-sh.uv / Git.Git / Gyan.FFmpeg / DenoLand.Deno
        goto :fail
    )
)
rem yt-dlp needs a JavaScript runtime to decode YouTube's audio links; without Deno, downloads fail.
where deno >nul 2>nul
if errorlevel 1 (
    echo ERROR: deno is not installed or not on PATH ^(needed for YouTube downloads^).
    echo Install it with: winget install DenoLand.Deno
    goto :fail
)

echo == PodBridge app environment
rem The venv lives at a short path: Pillow's DLLs fail to load from very long paths.
if not exist "%PBHOME%" mkdir "%PBHOME%"
if not exist "%VENV%" (
    uv venv --python 3.13 "%VENV%"
    if errorlevel 1 goto :fail
)
uv pip install --python "%VENV%" -r "%HERE%requirements.txt"
if errorlevel 1 goto :fail

rem Pinned to a release: Downtify's main branch is sometimes broken between releases.
echo == Downtify %DTTAG% (%DT%)
if not exist "%DT%\.git" (
    git -c core.longpaths=true clone --depth 1 --branch %DTTAG% https://github.com/henriquesebastiao/downtify.git "%DT%"
    if errorlevel 1 goto :fail
) else (
    git -C "%DT%" fetch --depth 1 origin tag %DTTAG%
    git -C "%DT%" -c advice.detachedHead=false checkout %DTTAG%
    if errorlevel 1 goto :fail
)
pushd "%DT%"
if not exist .venv (
    uv venv --python 3.13 .venv
    if errorlevel 1 goto :failpop
)
uv pip install --python .venv -r requirements.txt
if errorlevel 1 goto :failpop
rem YouTube changes often and older yt-dlp releases stop working; keep it current.
uv pip install --python .venv -U yt-dlp
where npm >nul 2>nul
if errorlevel 1 (
    echo WARNING: Node.js not found: Downtify's own web UI won't be built ^(PodBridge still works^).
) else (
    pushd frontend
    call npm ci --no-audit --no-fund
    call npx vite build
    popd
)
popd

echo.
echo Done. Start PodBridge by double-clicking PodBridge.vbs.
pause
exit /b 0

:failpop
popd
:fail
echo.
echo Setup stopped. Fix the problem above, then run setup.bat again.
pause
exit /b 1
