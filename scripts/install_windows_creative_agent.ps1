param(
    [string]$CrmUrl = "https://www.crmhay.cloud",
    [string]$RepoPath = "",
    [string]$OllamaModel = "qwen2.5:3b",
    [string]$ComfyCheckpoint = "v1-5-pruned-emaonly-fp16.safetensors",
    [string]$OutputDirectory = "E:\HAY DÙNG\AI_GENERATED",
    [string]$TaskName = "CRMHAY Windows AI Creative Agent"
)
$ErrorActionPreference = "Stop"
if (-not $RepoPath) { $RepoPath = Split-Path -Parent $PSScriptRoot }
$runner = Join-Path $PSScriptRoot "run_windows_creative_agent.ps1"
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw "Không tìm thấy run_windows_creative_agent.ps1." }
$null = Get-Command python -ErrorAction Stop
$secureToken = Read-Host "Dán khóa Agent vừa cấp trong CRMHAY" -AsSecureString
$tokenPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
try { $plainToken = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPtr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPtr) }
if ($plainToken.Length -lt 40) { throw "Khóa Agent không hợp lệ." }
$configDir = Join-Path $env:LOCALAPPDATA "CRMHAY"
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
$tokenPath = Join-Path $configDir "agent-token.dpapi"
$secureForDpapi = ConvertTo-SecureString $plainToken -AsPlainText -Force
ConvertFrom-SecureString $secureForDpapi | Set-Content -LiteralPath $tokenPath -Encoding ASCII
$plainToken = $null
$secureForDpapi = $null
$q = [char]34
$arguments = "-NoProfile -ExecutionPolicy Bypass -File $q$runner$q -CrmUrl $q$CrmUrl$q -OllamaModel $q$OllamaModel$q -ComfyCheckpoint $q$ComfyCheckpoint$q -OutputDirectory $q$OutputDirectory$q -TokenFile $q$tokenPath$q"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments -WorkingDirectory $RepoPath
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description "CRMHAY local AI agent; token protected with Windows DPAPI." -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Đã cài Agent tự khởi động khi đăng nhập Windows." -ForegroundColor Green
Write-Host "Khóa được mã hóa theo tài khoản Windows hiện tại bằng DPAPI." -ForegroundColor Green
Write-Host "Kiểm tra: Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo"
Write-Host "Ollama và ComfyUI cũng cần tự khởi động cùng Windows."
