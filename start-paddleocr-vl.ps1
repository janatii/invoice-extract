# PaddleOCR-VL 1.6 (stage 3 text/table recognition) on llama-server, port 8082.
#   The OCR service (start-ocr-service.ps1) sends it cropped page regions.
#   ~1-2 GB of VRAM; fits next to Qwen3-VL-8B on the XTX. -Device none = CPU only.
param([string]$Device = "Vulkan0", [int]$Port = 8082, [int]$Slots = 2, [string]$BindHost = "127.0.0.1")
$models = "C:\Users\janatii\models"
$ngl = if ($Device -eq "none") { 0 } else { 99 }
& "C:\Users\janatii\llama.cpp\llama-server.exe" `
    -m "$models\PaddleOCR-VL-1.6.gguf" --mmproj "$models\mmproj-PaddleOCR-VL-1.6.gguf" `
    --device $Device -ngl $ngl --temp 0 -np $Slots -c ($Slots * 8192) `
    --alias PaddleOCR-VL-1.6 --host $BindHost --port $Port
