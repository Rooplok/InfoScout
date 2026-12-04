$ErrorActionPreference = 'Stop'
$infoscoutHome = Join-Path $env:LOCALAPPDATA 'InfoScout'
$infoscoutRuntime = Join-Path $infoscoutHome 'runtime'
$infoscoutPython = Join-Path $infoscoutRuntime 'Scripts/python.exe'
$infoscoutConfig = Join-Path $PSScriptRoot 'pyproject.toml'
$infoscoutStamp = Join-Path $infoscoutRuntime 'dependencies.sha256'
$infoscoutHash = (Get-FileHash -LiteralPath $infoscoutConfig -Algorithm SHA256).Hash

if (-not (Test-Path -LiteralPath $infoscoutPython)) {
    python -m venv $infoscoutRuntime
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if (-not (Test-Path -LiteralPath $infoscoutStamp) -or
    (Get-Content -LiteralPath $infoscoutStamp -Raw).Trim() -ne $infoscoutHash) {
    $infoscoutInstall = @'
import subprocess
import sys
import tomllib
from pathlib import Path

config = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
raise SystemExit(subprocess.call([sys.executable, "-m", "pip", "install", *config["project"]["dependencies"]]))
'@
    $infoscoutInstall | & $infoscoutPython - $infoscoutConfig
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Set-Content -LiteralPath $infoscoutStamp -Value $infoscoutHash
}

$env:PYTHONPATH = Join-Path $PSScriptRoot 'src'
& $infoscoutPython -B -X utf8 -m infoscout --open
exit $LASTEXITCODE
