$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$env:PYTHONUTF8 = "1"
if ($env:PYTHONPATH) {
    $env:PYTHONPATH = "$Root;$env:PYTHONPATH"
} else {
    $env:PYTHONPATH = $Root
}

$VenvPy = Join-Path $Root ".venv\Scripts\python.exe"
$CliScript = Join-Path $Root "cli\chatroom.py"

if (Test-Path $VenvPy) {
    & $VenvPy $CliScript @args
    exit $LASTEXITCODE
}

$PyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
if ($PyCmd) {
    & $PyCmd.Source $CliScript @args
    exit $LASTEXITCODE
}

$PyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
if ($PyLauncher) {
    & $PyLauncher.Source -3 $CliScript @args
    exit $LASTEXITCODE
}

Write-Error "Python 3.10+ not found in PATH or .venv."
exit 9009
