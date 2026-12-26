param(
    [string]$CrmUrl = "https://www.crmhay.cloud",
    [string]$OllamaModel = "qwen2.5:3b",
    [string]$ComfyCheckpoint = "v1-5-pruned-emaonly-fp16.safetensors",
    [string]$OutputDirectory = "E:\HAY DÙNG\AI_GENERATED",
    [string]$TokenFile = ""
)
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$agentScript = Join-Path $PSScriptRoot "windows_creative_agent.py"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Không tìm thấy Python. Cài Python 3.10+ trước."
}
if (-not (Test-Path -LiteralPath $agentScript -PathType Leaf)) {
    throw "Không tìm thấy scripts\windows_creative_agent.py."
}
try {
    Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3 | Out-Null
} catch {
    throw "Ollama chưa chạy tại 127.0.0.1:11434."
}
try {
    Invoke-RestMethod -Uri "http://127.0.0.1:8188/system_stats" -TimeoutSec 3 | Out-Null
} catch {
    throw "ComfyUI chưa chạy tại 127.0.0.1:8188."
}
if ($TokenFile) {
    if (-not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) {
        throw "Không tìm thấy tệp khóa Agent đã mã hóa."
    }
    $encrypted = Get-Content -LiteralPath $TokenFile -Raw
    $secureToken = ConvertTo-SecureString $encrypted
} else {
    $secureToken = Read-Host "Dán khóa Agent đã cấp trong CRMHAY" -AsSecureString
}
$tokenPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
try {
    $env:CRM_AGENT_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPtr)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPtr)
}
$env:CRM_AGENT_URL = $CrmUrl.TrimEnd("/")
$env:CRM_AGENT_OLLAMA_URL = "http://127.0.0.1:11434"
$env:CRM_AGENT_OLLAMA_MODEL = $OllamaModel
$env:CRM_AGENT_COMFY_URL = "http://127.0.0.1:8188"
$env:CRM_AGENT_CHECKPOINT = $ComfyCheckpoint
$env:CRM_AGENT_OUTPUT_DIR = $OutputDirectory
Write-Host "Đã kiểm tra Ollama và ComfyUI. Đang chạy CRMHAY Windows AI Agent..." -ForegroundColor Green
try {
    while ($true) {
        python $agentScript
        $exitCode = $LASTEXITCODE
        if ($exitCode -eq 0) { break }
        Write-Warning "Windows AI Agent dừng với mã $exitCode. Tự khởi động lại sau 15 giây..."
        Start-Sleep -Seconds 15
    }
} finally {
    Remove-Item Env:CRM_AGENT_TOKEN -ErrorAction SilentlyContinue
}