# Start the app on port 8010 (all interfaces: LAN + https://invoices.janatii.net via nginx on rpi4).
# Port 8000 is avoided on purpose: NPM proxy host 21 (agg.janatii.net, no auth) points at PC:8000.
param([int]$Port = 8010, [string]$Host_ = "0.0.0.0")
& "$PSScriptRoot\.venv\Scripts\python.exe" -m uvicorn app.main:app --host $Host_ --port $Port --app-dir $PSScriptRoot --proxy-headers --forwarded-allow-ips "192.168.100.115,192.168.100.70"
