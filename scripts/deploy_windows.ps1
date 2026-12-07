param(
    [Parameter(Mandatory = $true)]
    [string]$SourcePath,

    [Parameter(Mandatory = $true)]
    [string]$DeployPath,

    [Parameter(Mandatory = $true)]
    [string]$PythonPath,

    [int]$Port = 5000
)

$ErrorActionPreference = 'Stop'

function Invoke-ProjectCopy {
    param(
        [string]$Source,
        [string]$Destination
    )

    $excludedDirectories = @(
        '.git',
        '.github',
        '.venv',
        '__pycache__',
        'instance',
        'node_modules',
        '.pytest_cache'
    )
    $excludedPaths = @($excludedDirectories | ForEach-Object {
        Join-Path $Source $_
    })
    $arguments = @(
        $Source,
        $Destination,
        '/E',
        '/COPY:DAT',
        '/R:2',
        '/W:2',
        '/NFL',
        '/NDL',
        '/NJH',
        '/NJS',
        '/NP',
        '/XD'
    ) + $excludedPaths + @('/XF', '.env', '*.pyc')

    & robocopy.exe @arguments
    if ($LASTEXITCODE -ge 8) {
        throw "Project copy failed with Robocopy exit code $LASTEXITCODE."
    }
}

function New-ProjectBackup {
    param([string]$Destination)

    $revisionMarker = Join-Path $DeployPath 'instance\deployed_revision'
    $revision = $null
    if (Test-Path -LiteralPath $revisionMarker) {
        $revision = (Get-Content -LiteralPath $revisionMarker -Raw).Trim()
        if ($revision -notmatch '^[0-9a-f]{40}$') {
            throw 'The previously deployed revision marker is invalid.'
        }
    }
    else {
        $revision = (& git -C $DeployPath rev-parse --verify 'HEAD^' 2>$null)
        if ($LASTEXITCODE -ne 0) {
            $revision = $null
        }
        else {
            $revision = $revision.Trim()
        }
    }

    if ($revision) {
        New-Item -ItemType Directory -Path $Destination | Out-Null
        $archivePath = Join-Path $env:TEMP ('crmhay-backup-' + [guid]::NewGuid().ToString('N') + '.zip')
        try {
            & git -C $DeployPath archive --format=zip "--output=$archivePath" $revision
            if ($LASTEXITCODE -ne 0) {
                throw 'Could not archive the previously deployed revision.'
            }
            Expand-Archive -LiteralPath $archivePath -DestinationPath $Destination
        }
        finally {
            if (Test-Path -LiteralPath $archivePath) {
                Remove-Item -LiteralPath $archivePath -Force
            }
        }
        return $revision
    }

    Invoke-ProjectCopy -Source $DeployPath -Destination $Destination
    return $null
}

function Stop-ProjectServer {
    $listenerIds = @(
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique
    )
    $currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    foreach ($listenerId in $listenerIds) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$listenerId"
        if (-not $process) {
            continue
        }
        $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwner
        if ($owner.ReturnValue -ne 0) {
            throw "Cannot verify the owner of the process using port $Port."
        }
        $processOwner = '{0}\{1}' -f $owner.Domain, $owner.User
        $processDirectory = Split-Path -Parent $process.ExecutablePath
        $pythonDirectory = Split-Path -Parent $PythonPath
        if (
            $processOwner -ine $currentUser -or
            $processDirectory -ine $pythonDirectory -or
            $process.CommandLine -notmatch '(?i)(waitress|crmhay-(?:waitress-)?bootstrap|crmhay-recovery)'
        ) {
            throw "Port $Port is owned by a different application; refusing to stop it."
        }
        Stop-Process -Id $listenerId -Force
    }

    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        $listeners = @(
            Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        )
        if (-not $listeners.Count) {
            return
        }
        Start-Sleep -Seconds 1
    }
    throw "Port $Port is still in use after stopping the existing server."
}

function Start-ProjectServer {
    $bootstrapPath = Join-Path $env:TEMP ('crmhay-waitress-bootstrap-' + [guid]::NewGuid().ToString('N') + '.py')
    $bootstrap = @'
import os
import sys
os.environ["CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER"] = "1"
sys.path.insert(0, os.getcwd())
from waitress import serve
from app import app
serve(app, host="127.0.0.1", port=5000, threads=8)
'@ -replace 'port=5000', "port=$Port"
    [System.IO.File]::WriteAllText($bootstrapPath, $bootstrap, [System.Text.Encoding]::ASCII)

    $instancePath = Join-Path $DeployPath 'instance'
    if (-not (Test-Path -LiteralPath $instancePath)) {
        New-Item -ItemType Directory -Path $instancePath | Out-Null
    }
    $stdoutPath = Join-Path $instancePath 'server.stdout.log'
    $stderrPath = Join-Path $instancePath 'server.stderr.log'
    $serverProcess = Start-Process `
        -FilePath $PythonPath `
        -ArgumentList ('-u "{0}"' -f $bootstrapPath) `
        -WorkingDirectory $DeployPath `
        -WindowStyle Hidden `
        -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath `
        -PassThru

    return [pscustomobject]@{
        Process = $serverProcess
        BootstrapPath = $bootstrapPath
    }
}

function Wait-ProjectReady {
    param([System.Diagnostics.Process]$Process)

    $lastFailure = 'No response received.'
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        if ($Process.HasExited) {
            $lastFailure = 'Server process exited before readiness was reached.'
            break
        }
        try {
            $response = Invoke-WebRequest `
                -UseBasicParsing `
                -Uri "http://127.0.0.1:$Port/readyz" `
                -TimeoutSec 3
            if ($response.StatusCode -eq 200) {
                return $true
            }
            $lastFailure = "Readiness endpoint returned HTTP $($response.StatusCode)."
        }
        catch {
            $lastFailure = $_.Exception.GetType().Name
        }
        Start-Sleep -Seconds 2
    }
    Write-Warning "CRM readiness check failed: $lastFailure"
    return $false
}

$SourcePath = (Resolve-Path -LiteralPath $SourcePath).Path
$DeployPath = [System.IO.Path]::GetFullPath($DeployPath)
if ($Port -lt 1 -or $Port -gt 65535) {
    throw 'Port must be between 1 and 65535.'
}
if ($SourcePath.TrimEnd('\') -ieq $DeployPath.TrimEnd('\')) {
    throw 'Source and deployment directories must be different.'
}
foreach ($requiredFile in @('app.py', 'requirements.txt')) {
    if (-not (Test-Path -LiteralPath (Join-Path $SourcePath $requiredFile))) {
        throw "Required source file is missing: $requiredFile"
    }
}
if (-not (Test-Path -LiteralPath $DeployPath)) {
    throw 'The production project directory does not exist.'
}
if (-not (Test-Path -LiteralPath $PythonPath)) {
    throw 'The configured Python executable does not exist.'
}
if ($env:DATABASE_URL -notmatch '^postgres(?:ql)?://') {
    throw 'The runner must inherit the configured production PostgreSQL DATABASE_URL.'
}
if ([string]::IsNullOrWhiteSpace($env:CRM_SECRET_KEY)) {
    throw 'The runner must inherit the configured production CRM_SECRET_KEY.'
}

$backupPath = Join-Path `
    (Split-Path -Parent $DeployPath) `
    ('.crmhay-deploy-backup-' + [guid]::NewGuid().ToString('N'))
$backupCreated = $false
$previousDeployedRevision = $null
$backupRevision = $null
$newServer = $null
$rollbackServer = $null
$deploymentSucceeded = $false

try {
    $revisionMarker = Join-Path $DeployPath 'instance\deployed_revision'
    if (Test-Path -LiteralPath $revisionMarker) {
        $previousDeployedRevision = (Get-Content -LiteralPath $revisionMarker -Raw).Trim()
    }
    $backupRevision = New-ProjectBackup -Destination $backupPath
    $backupCreated = $true
    Stop-ProjectServer
    & $PythonPath -m pip install -r (Join-Path $SourcePath 'requirements.txt')
    if ($LASTEXITCODE -ne 0) {
        throw "Dependency installation failed with exit code $LASTEXITCODE."
    }
    $sourceRevision = (& git -C $SourcePath rev-parse HEAD).Trim()
    $sourceRevisionExit = $LASTEXITCODE
    $deployRevision = (& git -C $DeployPath rev-parse HEAD).Trim()
    $deployRevisionExit = $LASTEXITCODE
    if (
        $sourceRevisionExit -eq 0 -and
        $deployRevisionExit -eq 0 -and
        $sourceRevision -eq $deployRevision
    ) {
        Write-Output 'Deployment directory already matches the source revision.'
    }
    else {
        Invoke-ProjectCopy -Source $SourcePath -Destination $DeployPath
    }
    $newServer = Start-ProjectServer

    if (-not (Wait-ProjectReady -Process $newServer.Process)) {
        throw 'The new CRM process did not pass its readiness check.'
    }
    $deployedRevision = (& git -C $SourcePath rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or $deployedRevision -notmatch '^[0-9a-f]{40}$') {
        throw 'Could not identify the deployed Git revision.'
    }
    Set-Content -LiteralPath $revisionMarker -Value $deployedRevision -Encoding ASCII
    $deploymentSucceeded = $true
    Write-Output 'CRM deployment completed and readiness check passed.'
}
catch {
    $deploymentError = $_
    if ($newServer -and -not $newServer.Process.HasExited) {
        Stop-Process -Id $newServer.Process.Id -Force
    }
    if ($backupCreated) {
        try {
            Invoke-ProjectCopy -Source $backupPath -Destination $DeployPath
            & $PythonPath -m pip install -r (Join-Path $backupPath 'requirements.txt')
            if ($LASTEXITCODE -ne 0) {
                throw "Restoring previous dependencies failed with exit code $LASTEXITCODE."
            }
            if ($previousDeployedRevision) {
                Set-Content -LiteralPath $revisionMarker -Value $previousDeployedRevision -Encoding ASCII
            }
            elseif ($backupRevision) {
                Set-Content -LiteralPath $revisionMarker -Value $backupRevision -Encoding ASCII
            }
            elseif (Test-Path -LiteralPath $revisionMarker) {
                Remove-Item -LiteralPath $revisionMarker -Force
            }
            Stop-ProjectServer
            $rollbackServer = Start-ProjectServer
            if (-not (Wait-ProjectReady -Process $rollbackServer.Process)) {
                throw 'The previous CRM version was restored but did not pass readiness.'
            }
        }
        catch {
            $rollbackMessage = $_.Exception.Message -replace '(?i)(postgres(?:ql)?://)[^@\s]+@', '$1<redacted>@'
            Write-Warning "CRM rollback failed: $($_.Exception.GetType().Name): $rollbackMessage"
        }
    }
    throw $deploymentError
}
finally {
    if ($newServer -and (Test-Path -LiteralPath $newServer.BootstrapPath)) {
        Remove-Item -LiteralPath $newServer.BootstrapPath -Force
    }
    if ($rollbackServer -and (Test-Path -LiteralPath $rollbackServer.BootstrapPath)) {
        Remove-Item -LiteralPath $rollbackServer.BootstrapPath -Force
    }
    if ($deploymentSucceeded -and (Test-Path -LiteralPath $backupPath)) {
        Remove-Item -LiteralPath $backupPath -Recurse -Force
    }
}
