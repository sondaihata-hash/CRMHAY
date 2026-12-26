param(
    [string]$ComfyRoot = "E:\\ComfyUI",
    [string]$MediaRoot = "E:\\HAY DÙNG",
    [switch]$StartComfyUI
)

$ErrorActionPreference = "Stop"
Write-Host "=== CRMHAY AI Creative Engine - Windows preflight ===" -ForegroundColor Cyan

function Test-Command($Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

$pythonOk = Test-Command "python"
$gitOk = Test-Command "git"
$ffmpegOk = Test-Command "ffmpeg"

Write-Host ("Python:  " + $(if ($pythonOk) { "OK" } else { "NOT FOUND" }))
Write-Host ("Git:     " + $(if ($gitOk) { "OK" } else { "NOT FOUND" }))
Write-Host ("FFmpeg:  " + $(if ($ffmpegOk) { "OK" } else { "NOT FOUND" }))
Write-Host ("Media:   " + $(if (Test-Path -LiteralPath $MediaRoot -PathType Container) { $MediaRoot } else { "NOT FOUND: $MediaRoot" }))

if (Test-Path -LiteralPath $MediaRoot -PathType Container) {
    [Environment]::SetEnvironmentVariable("CRM_MARKETING_MEDIA_ROOTS", $MediaRoot, "User")
    Write-Host "Saved CRM_MARKETING_MEDIA_ROOTS for the current Windows user." -ForegroundColor Green
} else {
    Write-Warning "Create the media folder first, or pass -MediaRoot with an existing directory."
}

[Environment]::SetEnvironmentVariable("CRM_CREATIVE_COMFYUI_URL", "http://127.0.0.1:8188", "User")

$gpuLauncher = Join-Path $ComfyRoot "run_nvidia_gpu.bat"
$cpuLauncher = Join-Path $ComfyRoot "run_cpu.bat"
$pythonLauncher = Join-Path $ComfyRoot "main.py"

if (Test-Path -LiteralPath $gpuLauncher) {
    Write-Host "ComfyUI NVIDIA launcher found." -ForegroundColor Green
} elseif (Test-Path -LiteralPath $cpuLauncher) {
    Write-Warning "Only the ComfyUI CPU launcher was found. Video/image diffusion will be slow."
} elseif (Test-Path -LiteralPath $pythonLauncher) {
    Write-Host "ComfyUI source installation found. Start it with: python main.py --listen 127.0.0.1 --port 8188"
} else {
    Write-Warning "ComfyUI not found at $ComfyRoot."
    Write-Host "Install the official ComfyUI Windows Portable package, then rerun this script."
    Write-Host "Official project: https://github.com/comfyanonymous/ComfyUI"
}

if ($StartComfyUI) {
    if (Test-Path -LiteralPath $gpuLauncher) {
        Start-Process -FilePath $gpuLauncher -WorkingDirectory $ComfyRoot
    } elseif (Test-Path -LiteralPath $pythonLauncher) {
        Start-Process -FilePath "python" -ArgumentList @("main.py", "--listen", "127.0.0.1", "--port", "8188") -WorkingDirectory $ComfyRoot
    } else {
        throw "No supported ComfyUI launcher was found. Install ComfyUI before using -StartComfyUI."
    }
    Start-Sleep -Seconds 5
}

try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:8188/system_stats" -TimeoutSec 3
    Write-Host "ComfyUI API: CONNECTED" -ForegroundColor Green
    if ($health.devices) {
        $health.devices | ForEach-Object { Write-Host ("Device: " + $_.name) }
    }
} catch {
    Write-Warning "ComfyUI API is not responding at 127.0.0.1:8188. Start ComfyUI and restart CRMHAY."
}

if (-not $ffmpegOk) {
    Write-Warning "Install FFmpeg and add its bin folder to PATH. The offline slideshow builder requires ffmpeg.exe."
}
Write-Host "Restart the CRMHAY process after changing Windows user environment variables." -ForegroundColor Yellow
