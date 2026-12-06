# Starts the ACE-Step xl-turbo engine API server (background window) + the AnySong backend, then opens the browser.
# Note: engine_base (port 8002) is spawned on-demand by backend/app.py only during Extract/Complete jobs.
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$engineDir = Join-Path $root "engine\ACE-Step-1.5"
$backendDir = Join-Path $root "backend"
$geminiDir = Join-Path $root "gemini_service"
$venvPython = Join-Path $backendDir ".venv\Scripts\python.exe"
$geminiVenvPython = Join-Path $geminiDir ".venv\Scripts\python.exe"
$engineExe = Join-Path $engineDir ".venv\Scripts\acestep-api.exe"

if (-not (Test-Path $engineDir)) {
    Write-Host "Engine not found. Run scripts\setup_engine.ps1 first."
    exit 1
}
if (-not (Test-Path $venvPython)) {
    Write-Host "Backend venv not found. Run scripts\setup_backend.ps1 first."
    exit 1
}

if (Test-Path $geminiVenvPython) {
    Write-Host "Starting Gemini automation service (new window, port 8004)..."
    Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$geminiDir'; & '$geminiVenvPython' service.py"
} else {
    Write-Host "gemini_service venv not found - skipping."
}

$engineCmd = if (Test-Path $engineExe) { "& '$engineExe' --host 127.0.0.1 --port 8001" } else { "uv run acestep-api --host 127.0.0.1 --port 8001" }
Write-Host "Starting ACE-Step engine - xl-turbo (new window, port 8001)..."
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$engineDir'; `$env:ACESTEP_INIT_LLM='false'; `$env:ACESTEP_OFFLOAD_TO_CPU='false'; `$env:ACESTEP_CONFIG_PATH='acestep-v15-xl-turbo'; $engineCmd"

Write-Host "Waiting for xl-turbo engine to become healthy..."
function Wait-EngineHealthy($port) {
    for ($i = 0; $i -lt 180; $i++) {
        try {
            $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$port/health" -TimeoutSec 2
            if ($resp.data.status -eq "ok") { return $true }
        } catch {}
        Start-Sleep -Seconds 2
    }
    return $false
}
if (-not (Wait-EngineHealthy 8001)) {
    Write-Host "xl-turbo engine (8001) did not report healthy in time - continuing anyway..."
}

Write-Host "Starting AnySong backend on http://127.0.0.1:8877 ..."
Start-Process "http://127.0.0.1:8877"
& $venvPython -m uvicorn app:app --host 127.0.0.1 --port 8877 --app-dir $backendDir
