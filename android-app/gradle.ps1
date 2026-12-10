$env:JAVA_HOME='C:\Program Files\Eclipse Adoptium\jdk-21.0.10.7-hotspot'
$env:JAVA_TOOL_OPTIONS='-Djdk.net.unixdomain.tmpdir=D:\gtmp -Djava.io.tmpdir=D:\gtmp'
$g=(Get-ChildItem "$env:USERPROFILE\.gradle\wrapper\dists\gradle-9.8.2-bin\*\gradle-9.8.2\bin\gradle.bat").FullName
Set-Location $PSScriptRoot
& $g @args --console=plain
