# Starts the live voice agent; works from any directory. The first run installs everything (about 7 GB).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    $py311 = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'
    if (Test-Path $py311) { & $py311 -m venv .venv } else { py -3.11 -m venv .venv }
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment (Python 3.11 needed).' }
}
# Reinstall only when the requirements changed, so that a normal start takes seconds.
$stamp = Join-Path $PSScriptRoot '.venv\requirements.sha256'
$hash = (Get-FileHash requirements.txt).Hash
if (-not (Test-Path $stamp) -or (Get-Content $stamp) -ne $hash) {
    & $venvPython -m pip install --progress-bar off torch==2.6.0+cu124 torchaudio==2.6.0+cu124 --extra-index-url https://download.pytorch.org/whl/cu124
    if ($LASTEXITCODE -ne 0) { throw 'Installing PyTorch failed.' }
    & $venvPython -m pip install -q -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }
    Set-Content $stamp $hash
}
& $venvPython setup_models.py
if ($LASTEXITCODE -ne 0) { throw 'Downloading the models failed.' }
& $venvPython agent.py @args
exit $LASTEXITCODE
