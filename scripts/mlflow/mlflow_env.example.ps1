# V6 MLflow environment (example). Dot-source it in a PowerShell session that runs research code:
#   . .\scripts\mlflow\mlflow_env.example.ps1
# Never put API keys, passwords or tokens into MLflow params/tags; the adapter redacts them, but do not rely on it.
$env:MLFLOW_TRACKING_URI = "http://127.0.0.1:5001"     # loopback only; the adapter rejects anything else
$env:MLFLOW_EXPERIMENT_NAME = "V6_MetaLabel_Cohort1"
$env:MLFLOW_ENABLED = "true"                             # "false" (default) = tracking is a no-op
$env:MLFLOW_DISABLE_TELEMETRY = "true"                   # no usage telemetry leaves this machine
$env:DO_NOT_TRACK = "true"
$env:MLFLOW_DISABLE_AGENT_HINT = "1"
# Optional:
# $env:MLFLOW_STORAGE_ROOT = "E:\trading-bot\claude-trading-bot\local_market_data\mlflow_tracking"
# $env:MLFLOW_HEALTH_RETRIES = "3"
# $env:MLFLOW_HEALTH_TIMEOUT_S = "5"
