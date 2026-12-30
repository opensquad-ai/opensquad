# dev_vite.ps1
# ============================================================
# Supervised Vite dev server for the web UI (default http://localhost:5173).
#
# The plain `npm run dev` dies with its parent terminal and, on this box, has
# twice exited with an unhandled ECONNRESET from a closed HMR socket. When it
# goes away the browser UI loses *both* its /api proxy and its WebSocket, which
# looks like "the whole app disconnected" even though the gateway is fine.
#
# This supervisor:
#   - runs detached (started with -WindowStyle Hidden by the caller)
#   - re-launches Vite with backoff whenever it exits
#   - refuses to double-start (pid file) and takes over an orphan Vite that is
#     already holding the port from this repo
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\dev_vite.ps1          # run in this console
#   powershell -ExecutionPolicy Bypass -File scripts\dev_vite.ps1 -Stop    # stop supervisor + its Vite
#
# Logs:
#   logs\dev_vite_supervisor.log   supervisor events (start / exit / restart)
#   logs\dev_vite.log              Vite stdout
#   logs\dev_vite.err.log          Vite stderr
# ============================================================

param(
    [switch]$Stop,
    [int]$Port = 5173
)

$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
$Frontend = Join-Path $Root "src\opensquad\gateway\nexuschat-pro"
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$SupervisorLog = Join-Path $LogDir "dev_vite_supervisor.log"
$ViteLog = Join-Path $LogDir "dev_vite.log"
$ViteErrLog = Join-Path $LogDir "dev_vite.err.log"
$PidFile = Join-Path $LogDir "dev_vite_supervisor.pid"
$MaxLogBytes = 20MB

function Write-Sup([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $SupervisorLog -Value $line -Encoding utf8
    Write-Host $line
}

function Get-PortPids([int]$p) {
    $lines = netstat -ano | Select-String -Pattern ":$p\s+.*LISTENING"
    $out = @()
    foreach ($l in $lines) {
        if ($l -match "\s+(\d+)\s*$") { $out += [int]$Matches[1] }
    }
    return $out | Select-Object -Unique
}

function Get-ProcCmd([int]$procId) {
    try {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if ($p) { return [string]$p.CommandLine }
    } catch { }
    return ""
}

function Stop-ViteOnPort() {
    foreach ($procId in @(Get-PortPids $Port)) {
        $cmd = Get-ProcCmd $procId
        # Only touch a Vite that belongs to THIS checkout.
        if ($cmd -match "vite" -and $cmd -match "nexuschat-pro") {
            Write-Sup "stopping orphan vite pid=$procId"
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        } else {
            Write-Sup "port $Port held by pid=$procId (not this repo's vite) — leaving it alone"
        }
    }
}

function Rotate-Log([string]$path) {
    if ((Test-Path $path) -and ((Get-Item $path).Length -gt $MaxLogBytes)) {
        Move-Item -Force $path "$path.1"
    }
}

# ---------- stop ----------
if ($Stop) {
    $supPid = 0
    if (Test-Path $PidFile) {
        $supPid = [int](Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    }
    if ($supPid -gt 0) {
        $cmd = Get-ProcCmd $supPid
        if ($cmd -match "dev_vite") {
            Write-Host "[dev_vite] stopping supervisor pid=$supPid"
            Stop-Process -Id $supPid -Force -ErrorAction SilentlyContinue
        }
    }
    Stop-ViteOnPort
    Remove-Item -Force -ErrorAction SilentlyContinue $PidFile
    Write-Host "[dev_vite] stopped"
    exit 0
}

# ---------- single instance ----------
if (Test-Path $PidFile) {
    $old = [int](Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($old -gt 0 -and (Get-ProcCmd $old) -match "dev_vite") {
        Write-Host "[dev_vite] supervisor already running (pid=$old). Use -Stop first."
        exit 0
    }
}
Set-Content -Path $PidFile -Value $PID -Encoding ascii

Write-Sup "supervisor started (pid=$PID, port=$Port, frontend=$Frontend)"
Stop-ViteOnPort

$backoff = 2
while ($true) {
    if (-not (Test-Path $PidFile)) {
        Write-Sup "pid file removed — supervisor exiting"
        break
    }
    Rotate-Log $ViteLog
    Rotate-Log $ViteErrLog

    $started = Get-Date
    Write-Sup "starting vite"
    $proc = $null
    try {
        $proc = Start-Process -FilePath "npx.cmd" `
            -ArgumentList @("vite", "--host", "0.0.0.0", "--port", "$Port", "--strictPort") `
            -WorkingDirectory $Frontend `
            -RedirectStandardOutput $ViteLog -RedirectStandardError $ViteErrLog `
            -WindowStyle Hidden -PassThru
    } catch {
        Write-Sup ("could not start vite: {0}" -f $_)
    }

    if ($proc) {
        try { Wait-Process -Id $proc.Id } catch { }
        $ranFor = [int]((Get-Date) - $started).TotalSeconds
        $code = $null
        try { $code = $proc.ExitCode } catch { }
        Write-Sup ("vite exited (code={0}) after {1}s" -f $code, $ranFor)
        if ($ranFor -gt 60) { $backoff = 2 }
    }

    if (-not (Test-Path $PidFile)) { break }
    Write-Sup "restarting in ${backoff}s"
    Start-Sleep -Seconds $backoff
    $backoff = [Math]::Min(30, $backoff * 2)
}

Remove-Item -Force -ErrorAction SilentlyContinue $PidFile
Write-Sup "supervisor stopped"
