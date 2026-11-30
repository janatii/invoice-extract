# Local development: web front end on :8000, accounts in web\data\accounts.db (SQLite),
# engine expected on BACKEND_URL (start ..\backend\run.ps1 first; it listens on :8010).
param([int]$Port = 8000, [string]$Host_ = "127.0.0.1")
if (-not $env:BACKEND_URL) { $env:BACKEND_URL = "http://127.0.0.1:8010" }
& "$PSScriptRoot\..\.venv\Scripts\python.exe" -m uvicorn webapp.main:app --host $Host_ --port $Port --app-dir $PSScriptRoot --reload
