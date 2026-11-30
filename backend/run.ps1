# Start the extraction engine (API only) on port 8010, SQLite + uploads in ..\data.
# Port 8000 is avoided on purpose: NPM proxy host 21 (agg.janatii.net, no auth) points at PC:8000.
# The web front end (..\web\run.ps1) talks to it on BACKEND_URL=http://127.0.0.1:8010.
param([int]$Port = 8010, [string]$Host_ = "0.0.0.0")
if (-not $env:DATA_DIR) { $env:DATA_DIR = (Resolve-Path "$PSScriptRoot\..\data").Path }
& "$PSScriptRoot\..\.venv\Scripts\python.exe" -m uvicorn app.main:app --host $Host_ --port $Port --app-dir $PSScriptRoot --proxy-headers --forwarded-allow-ips "192.168.100.115,192.168.100.70"
