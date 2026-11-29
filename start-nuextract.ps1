# NuExtract 2.0 2B on llama-server (port 8081, separate from the main llama-server on 8080).
#   -Slots: parallel requests the server handles; keep it >= the app's worker count.
#   --jinja is required: the app passes the NuExtract template via chat_template_kwargs.
#   -BindHost 0.0.0.0: reachable from the LAN (needed when the app runs in Docker on the rpi5).
param([int]$Slots = 4, [int]$CtxPerSlot = 16384, [string]$Device = "Vulkan0", [int]$Port = 8081, [string]$BindHost = "127.0.0.1")
$models = "C:\Users\janatii\models"
& "C:\Users\janatii\llama.cpp\llama-server.exe" `
    -m "$models\NuExtract-2.0-2B-Q8_0.gguf" --mmproj "$models\mmproj-NuExtract-2.0-2B-BF16.gguf" `
    --device $Device -ngl 99 --jinja --temp 0 `
    -np $Slots -c ($Slots * $CtxPerSlot) --host $BindHost --port $Port
