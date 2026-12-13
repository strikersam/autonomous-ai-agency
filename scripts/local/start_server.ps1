# Local LLM Server - Windows Startup Script
# Starts: colibri brain watchdog -> Auth Proxy -> Cloudflare Tunnel
# All paths resolved from .env or auto-detected from PATH.

$ErrorActionPreference = "Stop"

$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path
$ROOT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$ENV_FILE   = "$ROOT\.env"
$LOG_DIR    = "$ROOT\logs"

# -- Load .env ------------------------------------------------------------------
if (Test-Path $ENV_FILE) {
    Get-Content $ENV_FILE | Where-Object { $_ -notmatch "^\s*#" -and $_ -match "=" } | ForEach-Object {
        $parts = $_ -split "=", 2
        [System.Environment]::SetEnvironmentVariable($parts[0].Trim(), $parts[1].Trim(), "Process")
    }
    Write-Host "[OK] Loaded .env" -ForegroundColor Green
} else {
    Write-Host "[FAIL] .env not found. Copy .env.example to .env and configure it." -ForegroundColor Red
    exit 1
}

New-Item -ItemType Directory -Force -Path $LOG_DIR | Out-Null

# -- Resolve executables --------------------------------------------------------
# OLLAMA_EXE: explicit path in .env, or search PATH
$ollamaExe = $env:OLLAMA_EXE
if (-not $ollamaExe) {
    $found = Get-Command ollama -ErrorAction SilentlyContinue
    if ($found) { $ollamaExe = $found.Source }
}
if (-not $ollamaExe -or -not (Test-Path $ollamaExe)) {
    Write-Host "[FAIL] Ollama not found. Set OLLAMA_EXE in .env or install Ollama." -ForegroundColor Red
    exit 1
}

# PYTHON_EXE: explicit path in .env, or search PATH
$pythonExe = $env:PYTHON_EXE
if (-not $pythonExe) {
    foreach ($cmd in @("python", "python3")) {
        try {
            $null = & $cmd --version 2>&1
            if ($LASTEXITCODE -eq 0) { $pythonExe = $cmd; break }
        } catch {}
    }
}
if (-not $pythonExe) {
    Write-Host "[FAIL] Python not found. Set PYTHON_EXE in .env or install Python 3." -ForegroundColor Red
    exit 1
}

# NGROK_EXE: explicit path in .env, or search default pyngrok install location + PATH
$ngrokExe = $env:NGROK_EXE
if (-not $ngrokExe) {
    $candidates = @(
        "$env:LOCALAPPDATA\ngrok\ngrok.exe",
        "ngrok"
    )
    foreach ($c in $candidates) {
        try {
            & $c version 2>&1 | Out-Null
            if ($LASTEXITCODE -eq 0) { $ngrokExe = $c; break }
        } catch {}
    }
}

# -- Step 1: Start colibri brain watchdog ---------------------------------------
# Swap (2026-07-x): Ollama was the default local-LLM runtime. The operator
# switched the agency brain to JustVugg/colibri (GLM-5.2 744B MoE served on
# :8081). The colibri monitor supervises the openai_server.py + glm.exe
# subprocess pair and auto-restarts on crash. Ollama stays available — to
# use it instead, set BRAIN_PREFERENCE=ollama and run `run_ollama.bat`
# manually (or service_manager.ServiceManager.start("ollama")).
$colibriMonitor = $null
if ($env:COLIBRI_ENABLED -match '^(1|true|yes|on)$') {
    Write-Host ""
    Write-Host "[1/3] Starting colibri brain watchdog..." -ForegroundColor Cyan

    # Kill any prior monitor so we don't double-launch.
    Get-Process -Name "python" -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -match 'monitor_colibri\.py supervise'
    } | ForEach-Object {
        try { Stop-Process -Id $_.Id -Force -ErrorAction Stop; Write-Host "[colibri] Killed prior monitor PID $($_.Id)" } catch {}
    }
    Start-Sleep -Seconds 1

    $colibriMonitor = Start-Process -FilePath $pythonExe `
        -ArgumentList @('scripts/monitor_colibri.py', 'supervise') `
        -WorkingDirectory $ROOT `
        -RedirectStandardOutput "$LOG_DIR\colibri-monitor.log" `
        -RedirectStandardError  "$LOG_DIR\colibri-monitor-err.log" `
        -WindowStyle Hidden -PassThru

    Write-Host "[OK] Colibri monitor (PID $($colibriMonitor.Id)) - supervises openai_server.py + glm.exe; resets on crash." -ForegroundColor Green

    # Best-effort readiness probe. The monitor keeps retrying on its own; we don't
    # exit 1 here so a slow model load never aborts the rest of the boot sequence.
    for ($i = 1; $i -le 6; $i++) {
        Start-Sleep -Seconds 5
        try {
            $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8081/v1/models" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
            if ($resp.StatusCode -eq 200) {
                Write-Host "     - /v1/models OK" -ForegroundColor Gray
                break
            }
        } catch {}
        if ($i -eq 6) {
            Write-Host "     - /v1/models not yet responding; monitor will keep retrying (see logs\colibri-monitor-err.log)" -ForegroundColor Yellow
        }
    }
} else {
    # Colibri off: the brain is local Ollama. Ollama's own Startup shortcut
    # launches it at login; wait for it (start it if it never comes up) so the
    # proxy does not report an empty model list to the cloud.
    Write-Host ""
    Write-Host "[1/3] Colibri disabled (COLIBRI_ENABLED) - waiting for Ollama..." -ForegroundColor Cyan
    # 127.0.0.1, not localhost: Windows PowerShell tries ::1 first and Ollama only listens on IPv4.
    $ollamaUrl = if ($env:OLLAMA_BASE) { $env:OLLAMA_BASE -replace "//localhost", "//127.0.0.1" } else { "http://127.0.0.1:11434" }
    $ollamaUp = $false
    for ($i = 1; $i -le 90; $i++) {
        try { Invoke-RestMethod "$ollamaUrl/api/tags" -TimeoutSec 2 | Out-Null; $ollamaUp = $true; break } catch {}
        if ($i -eq 20) { Start-Process -FilePath $ollamaExe -ArgumentList "serve" -WindowStyle Hidden }
        Start-Sleep -Seconds 2
    }
    if ($ollamaUp) {
        Write-Host "[OK] Ollama serving at $ollamaUrl" -ForegroundColor Green
    } else {
        Write-Host "[WARN] Ollama not reachable at $ollamaUrl - the proxy starts anyway; the cloud falls back until it is." -ForegroundColor Yellow
    }
}

# -- Step 2: Start Auth Proxy ---------------------------------------------------
Write-Host ""
Write-Host "[2/3] Starting Auth Proxy..." -ForegroundColor Cyan

Get-WmiObject Win32_Process | Where-Object {
    $_.CommandLine -like "*proxy:app*"
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

$proxyProc = Start-Process -FilePath "$SCRIPT_DIR\run_proxy.bat" `
    -WorkingDirectory $ROOT `
    -RedirectStandardOutput "$LOG_DIR\proxy.log" `
    -RedirectStandardError  "$LOG_DIR\proxy-err.log" `
    -WindowStyle Hidden -PassThru

# Cold start at login imports the whole app; give it a minute.
for ($i = 1; $i -le 60; $i++) {
    Start-Sleep -Seconds 1
    try {
        $listener = Get-NetTCPConnection -LocalPort $env:PROXY_PORT -State Listen -ErrorAction Stop | Select-Object -First 1
        if ($listener) {
            Write-Host "[OK] Auth Proxy running on port $($env:PROXY_PORT) (PID $($proxyProc.Id))" -ForegroundColor Green
            try {
                $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$($env:PROXY_PORT)/health" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
                if ($resp.StatusCode -eq 200) {
                    Write-Host "     - Health endpoint responded" -ForegroundColor Gray
                }
            } catch {
                Write-Host "     - Health endpoint not ready yet, but the port is listening" -ForegroundColor Gray
            }
            break
        }
    } catch {}
    if ($i -eq 60) {
        Write-Host "[FAIL] Proxy did not start. Check $LOG_DIR\proxy-err.log" -ForegroundColor Red
        exit 1
    }
    if ($i % 10 -eq 0) { Write-Host "  Waiting for proxy... ($i/60)" }
}

# -- Step 3: Start ngrok Tunnel ------------------------------------------------
Write-Host ""
Write-Host "[3/3] Starting ngrok Tunnel..." -ForegroundColor Cyan

$ngrokProc = $null

if (-not $ngrokExe) {
    Write-Host "[SKIP] ngrok not found. Install via: pip install pyngrok" -ForegroundColor Yellow
    Write-Host "       Local only: http://localhost:$($env:PROXY_PORT)" -ForegroundColor Yellow
} else {
    Get-Process -Name "ngrok" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500

    $ngrokProc = Start-Process -FilePath "$SCRIPT_DIR\run_tunnel.bat" `
        -WorkingDirectory $ROOT `
        -RedirectStandardOutput "$LOG_DIR\tunnel.log" `
        -RedirectStandardError  "$LOG_DIR\tunnel-err.log" `
        -WindowStyle Hidden -PassThru

    # Wait for ngrok local API to become ready (up to 15s)
    $tunnelUrl = ""
    for ($i = 1; $i -le 15; $i++) {
        Start-Sleep -Seconds 1
        try {
            $apiResp = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 2 -ErrorAction Stop
            $https = $apiResp.tunnels | Where-Object { $_.public_url -like "https://*" } | Select-Object -First 1
            if ($https) {
                $tunnelUrl = $https.public_url
                # Persist as PUBLIC_URL so admin UI and proxy reflect it immediately
                [System.Environment]::SetEnvironmentVariable("PUBLIC_URL", $tunnelUrl, "Process")
                break
            }
        } catch {}
    }

    Write-Host "[OK] Tunnel started (PID $($ngrokProc.Id))" -ForegroundColor Green
    if ($tunnelUrl) {
        Write-Host ""
        Write-Host "  >>> Public URL: $tunnelUrl <<<" -ForegroundColor Yellow
        try {
            $tunnelUrl | Set-Clipboard
            Write-Host "  (URL copied to clipboard)" -ForegroundColor Gray
        } catch {
            Write-Host "  (Could not copy URL to clipboard in this session)" -ForegroundColor Gray
        }
        Write-Host ""
    } else {
        Write-Host "  Could not detect URL yet - check Admin UI or http://localhost:4040" -ForegroundColor Yellow
    }
}

# -- Step 4 (removed; colibri monitor now lives in Step 1) ---------------------
# The colibri monitor is now launched UNCONDITIONALLY in Step 1. This block was
# the previous opt-in path (gated on $env:BRAIN_PREFERENCE=colibri).  Operators
# who need the legacy ollama path can set BRAIN_PREFERENCE=ollama and run
# `run_ollama.bat` manually; the underlying brain resolver still understands
# ollama as a fallback provider (see brain_policy.py / packages/ai/brain.py).

# -- Save PIDs ------------------------------------------------------------------
@{
    colibri_monitor = if ($colibriMonitor) { $colibriMonitor.Id } else { $null }
    proxy           = $proxyProc.Id
    tunnel          = if ($ngrokProc) { $ngrokProc.Id } else { $null }
} | ConvertTo-Json | Set-Content "$ROOT\server.pids"

# -- Summary --------------------------------------------------------------------
Write-Host ""
Write-Host "=======================================================" -ForegroundColor Cyan
Write-Host " Local LLM Server is Running!" -ForegroundColor Green
Write-Host "=======================================================" -ForegroundColor Cyan
Write-Host " Local:   http://localhost:$($env:PROXY_PORT)"
Write-Host " Health:  http://localhost:$($env:PROXY_PORT)/health"
Write-Host " Logs:    $LOG_DIR\"
Write-Host " Stop:    .\scripts\local\stop_server.ps1"
Write-Host "=======================================================" -ForegroundColor Cyan
