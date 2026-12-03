<#
.SYNOPSIS
  Start the V6 local MLflow tracking server in this terminal (Ctrl+C stops it).

.DESCRIPTION
  - Uses the project's .venv (never a global Python).
  - Validates the pinned MLflow version and the storage directories.
  - Binds to 127.0.0.1 only. Metadata: SQLite (absolute path). Artifacts: local filesystem.
  - If the port is taken by another program, reports it and exits; it never stops that program.

.EXAMPLE
  cd E:\trading-bot\claude-trading-bot
  powershell -ExecutionPolicy Bypass -File scripts\mlflow\start_mlflow.ps1
  # then open http://127.0.0.1:5001
#>
param(
    [int]$Port = 5001,
    [string]$StorageRoot = ""
)
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Py = Join-Path $Repo ".venv\Scripts\python.exe"
if (-not $StorageRoot) { $StorageRoot = Join-Path $Repo "local_market_data\mlflow_tracking" }
$Pinned = "3.18.0"

if (-not (Test-Path $Py)) { Write-Error "Project venv not found: $Py"; exit 1 }

$env:MLFLOW_DISABLE_TELEMETRY = "true"
$env:DO_NOT_TRACK = "true"
$env:MLFLOW_DISABLE_AGENT_HINT = "1"

$ver = & $Py -c "import importlib.metadata as m; print(m.version('mlflow'))" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $ver) { Write-Error "MLflow is not installed in .venv. Run: $Py -m pip install -r ml_data\requirements.txt -c ml_data\requirements-mlflow.lock.txt"; exit 1 }
if ($ver.Trim() -ne $Pinned) { Write-Error "MLflow $ver found, pinned version is $Pinned"; exit 1 }

foreach ($d in @($StorageRoot, (Join-Path $StorageRoot "artifacts"), (Join-Path $StorageRoot "logs"), (Join-Path $StorageRoot "reports"))) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d | Out-Null }
}

$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    $owner = ($busy | Select-Object -First 1).OwningProcess
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$owner" -ErrorAction SilentlyContinue
    $isMlflow = $proc -and ($proc.CommandLine -match "mlflow|uvicorn")
    if ($isMlflow) {
        Write-Host "[mlflow] port $Port is already served by PID $owner ($($proc.Name)); it is probably the tracking server." -ForegroundColor Yellow
        Write-Host "[mlflow] UI: http://127.0.0.1:$Port   (check: powershell -File scripts\mlflow\check_mlflow.ps1)"
        exit 0
    }
    Write-Host "[mlflow] PORT CONFLICT: 127.0.0.1:$Port is used by PID $owner ($($proc.Name)). Nothing was stopped." -ForegroundColor Red
    Write-Host "[mlflow] Use another port:  powershell -ExecutionPolicy Bypass -File scripts\mlflow\start_mlflow.ps1 -Port 5002"
    Write-Host "[mlflow] and set:           `$env:MLFLOW_TRACKING_URI = 'http://127.0.0.1:5002'"
    exit 2
}

Write-Host "[mlflow] MLflow $ver | storage: $StorageRoot | bind: 127.0.0.1:$Port" -ForegroundColor Cyan
Set-Location $Repo
& $Py -m ml_data.experiments.mlflow_tracking serve --port $Port --storage-root $StorageRoot
exit $LASTEXITCODE
