' Starts PodBridge without a console window. Pass /background to run hidden (for Startup).
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
args = ""
If WScript.Arguments.Count > 0 Then
  If LCase(WScript.Arguments(0)) = "/background" Then args = " --background"
End If
Set sh = CreateObject("WScript.Shell")
pbhome = sh.ExpandEnvironmentStrings("%PODBRIDGE_HOME%")
If pbhome = "%PODBRIDGE_HOME%" Then pbhome = sh.ExpandEnvironmentStrings("%USERPROFILE%") & "\PodBridge"
sh.CurrentDirectory = here
py = pbhome & "\venv\Scripts\pythonw.exe"
If Not fso.FileExists(py) Then
  If args = "" Then MsgBox "PodBridge isn't set up yet (its Python environment is missing: " & py & ")." & vbCrLf & vbCrLf & _
    "Right-click setup.ps1 in this folder and choose Run with PowerShell, then open PodBridge.vbs again." & vbCrLf & _
    "setup.ps1 needs uv, git, ffmpeg and Deno installed; if it stops with an error, install what it names and run it again.", 48, "PodBridge"
  WScript.Quit 1
End If
sh.Run """" & py & """ -m podbridge" & args, 0, False
