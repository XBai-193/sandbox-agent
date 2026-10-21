# Start the Agent service (backend) with live logs.
# Usage:
#   .\scripts\start_agent.ps1                 # port 8000, log to workspace/agent.log
#   .\scripts\start_agent.ps1 -Port 8011
#   .\scripts\start_agent.ps1 -LogLevel debug -AccessLog
#   .\scripts\start_agent.ps1 -NoLogFile      # console only
param(
    [int]$Port = 8000,
    [ValidateSet("debug", "info", "warning", "error")]
    [string]$LogLevel = "info",
    [string]$LogFile = "workspace/agent.log",
    [switch]$AccessLog,
    [switch]$NoLogFile
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$cliArgs = @("sandbox-agent-web", "--port", "$Port", "--log-level", $LogLevel)
if (-not $NoLogFile) {
    $cliArgs += @("--log-file", $LogFile)
    Write-Host "Log file   -> $LogFile" -ForegroundColor DarkGray
}
if ($AccessLog) { $cliArgs += "--access-log" }

Write-Host "Agent API  -> http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host "Health     -> http://127.0.0.1:$Port/api/health" -ForegroundColor DarkGray
Write-Host ""

uv run @cliArgs
exit $LASTEXITCODE
