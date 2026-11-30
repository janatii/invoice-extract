# Stage 3 OCR service (PaddleOCR-VL pipeline: layout, reading order, tables, boxes) on port 8091.
#   Needs start-paddleocr-vl.ps1 running. First run downloads the layout model (~100 MB).
#   -BindHost 0.0.0.0 so the app on the rpi5 can reach it (OCR_SERVICE_URL=http://192.168.100.21:8091).
#   Setup: python -m venv ocr_service\.venv; ocr_service\.venv\Scripts\pip install -r ocr_service\requirements.txt
param([int]$Port = 8091, [string]$BindHost = "127.0.0.1", [string]$VlUrl = "http://127.0.0.1:8082/v1")
$env:PADDLEOCR_VL_URL = $VlUrl
& "$PSScriptRoot\ocr_service\.venv\Scripts\python.exe" -m uvicorn server:app --app-dir "$PSScriptRoot\ocr_service" --host $BindHost --port $Port
