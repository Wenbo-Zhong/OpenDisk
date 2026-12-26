$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) { throw 'Missing project .venv' }
    & $python -m opendisk.smartmontools
    if ($LASTEXITCODE) { throw 'Bundled smartmontools validation failed' }
    $vendor = 'opendisk/vendor/smartmontools'
    $payload = Join-Path $PSScriptRoot $vendor
    $assets = @('--add-data',"${payload}/smartctl.exe:${vendor}",'--add-data',"${payload}/drivedb.h:${vendor}")
    $options = @('-m','PyInstaller','--onefile','--noconfirm','--noupx','--specpath','build','--log-level','WARN') + $assets
    & $python @options --windowed --name OpenDisk --exclude-module mcp start_gui.py
    if ($LASTEXITCODE) { throw 'OpenDisk GUI build failed' }
    & $python @options --console --name OpenDisk-MCP --exclude-module wx --copy-metadata mcp start_mcp.py
    if ($LASTEXITCODE) { throw 'OpenDisk MCP build failed' }
    Get-ChildItem -LiteralPath dist\OpenDisk.exe,dist\OpenDisk-MCP.exe | Select-Object Name,Length
    & $python package_release.py
    if ($LASTEXITCODE) { throw 'Release packaging failed' }
} finally {
    Pop-Location
}
