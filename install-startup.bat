@echo off
rem Run PodBridge hidden at Windows sign-in, so iPods sync whenever they're plugged in.
rem Undo: delete "PodBridge.lnk" from shell:startup.
set "HERE=%~dp0"
if "%HERE:~-1%"=="\" set "HERE=%HERE:~0,-1%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'PodBridge.lnk'; $s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk); $s.TargetPath = 'wscript.exe'; $s.Arguments = '\"%HERE%\PodBridge.vbs\" /background'; $s.WorkingDirectory = '%HERE%'; $s.Save(); Write-Host \"PodBridge will start with Windows ($lnk)\""
pause
