<#
.SYNOPSIS
  Health / connection diagnostic for the V6 local MLflow tracking server (read-only).
  Prints configuration, /health, server version, listening addresses (must be 127.0.0.1 only)
  and whether the port answers on any non-loopback address (must be none).
#>
param([int]$Port = 0)
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Py = Join-Path $Repo ".venv\Scripts\python.exe"
if ($Port -gt 0) { $env:MLFLOW_TRACKING_URI = "http://127.0.0.1:$Port" }
$env:MLFLOW_DISABLE_TELEMETRY = "true"
$env:DO_NOT_TRACK = "true"
$env:MLFLOW_DISABLE_AGENT_HINT = "1"
Set-Location $Repo
& $Py -m ml_data.experiments.mlflow_tracking doctor
exit $LASTEXITCODE
