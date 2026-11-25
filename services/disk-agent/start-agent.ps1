# Starts the disk agent; works from any directory. Config comes from the repo-root .env.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    $py313 = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'
    if (Test-Path $py313) { & $py313 -m venv .venv } else { py -3.13 -m venv .venv }
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment (Python 3.13 needed).' }
}
& $venvPython -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }
& $venvPython agent.py
exit $LASTEXITCODE
