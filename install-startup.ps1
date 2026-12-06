# Run PodBridge hidden at Windows sign-in, so iPods sync whenever they're plugged in.
# Undo: delete "PodBridge.lnk" from shell:startup.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "PodBridge.lnk"
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = "wscript.exe"
$s.Arguments = "`"$here\PodBridge.vbs`" /background"
$s.WorkingDirectory = $here
$s.Save()
Write-Host "PodBridge will start with Windows ($lnk)"
