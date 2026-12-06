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
sh.Run """" & pbhome & "\venv\Scripts\pythonw.exe"" -m podbridge" & args, 0, False
