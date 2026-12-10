# Desktop tests for the FAT32 driver: formats disk images (512 B and 4096 B sectors, with and without
# an MBR), writes/renames/deletes/fills them, checks the result with the driver's own consistency
# checker, then re-reads every file with an independent library (pyfatfs). Needs JDK + Python.
param([string]$Work = "$env:TEMP\fat32-test")
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot; $src = "$here\..\src\com\podbridge\usbtest"; $t = "$here\com\podbridge\usbtest"
New-Item -ItemType Directory -Force $Work, "$Work\out" | Out-Null
javac -encoding UTF-8 -d "$Work\out" "$src\RawDisk.java" "$src\DevIO.java" "$src\Fat32.java" "$t\FileDisk.java" "$t\Mkfs.java" "$t\Fat32Test.java"
if ($LASTEXITCODE) { throw "javac failed" }
java -cp "$Work\out" com.podbridge.usbtest.Fat32Test $Work
if ($LASTEXITCODE) { throw "driver tests failed" }
python -m pip install --quiet --target "$Work\pylib" pyfatfs
python "$here\independent_check.py" $Work
