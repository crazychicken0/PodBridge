# Builds the PodBridge USB test APK with the plain Android SDK tools (no Gradle).
$ErrorActionPreference = "Stop"
$sdk = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { "$env:USERPROFILE\Android\Sdk" }
$bt  = (Get-ChildItem "$sdk\build-tools" | Sort-Object Name -Descending | Select-Object -First 1).FullName
$jar = (Get-ChildItem "$sdk\platforms" | Sort-Object Name -Descending | Select-Object -First 1).FullName + "\android.jar"
$ks  = "$env:USERPROFILE\.android\debug.keystore"
$here = $PSScriptRoot; $out = "$here\build"
Remove-Item -Recurse -Force $out -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$out\classes" | Out-Null

& "$bt\aapt2.exe" link -o "$out\base.apk" --manifest "$here\AndroidManifest.xml" -I $jar --min-sdk-version 24 --target-sdk-version 34
if ($LASTEXITCODE) { throw "aapt2 failed" }
javac --release 11 -Xlint:-options -d "$out\classes" -cp $jar (Get-ChildItem "$here\src" -Recurse -Filter *.java).FullName
if ($LASTEXITCODE) { throw "javac failed" }
& "$bt\d8.bat" --lib $jar --min-api 24 --output $out (Get-ChildItem "$out\classes" -Recurse -Filter *.class).FullName
if ($LASTEXITCODE) { throw "d8 failed" }
Push-Location $out; jar uf base.apk classes.dex; Pop-Location
& "$bt\zipalign.exe" -p -f 4 "$out\base.apk" "$out\aligned.apk"
& "$bt\apksigner.bat" sign --ks $ks --ks-pass pass:android --key-pass pass:android --out "$out\PodBridge-USB-test.apk" "$out\aligned.apk"
if ($LASTEXITCODE) { throw "apksigner failed" }
& "$bt\apksigner.bat" verify --print-certs "$out\PodBridge-USB-test.apk" | Select-Object -First 3
"Built $out\PodBridge-USB-test.apk ($([int]((Get-Item "$out\PodBridge-USB-test.apk").Length/1KB)) KB)"
