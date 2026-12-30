<#
.SYNOPSIS
  OpenSquad CLI installer for Windows.

.DESCRIPTION
  irm https://opensquad-ai.github.io/opensquad/install.ps1 | iex

  With options (the pipe form cannot pass arguments):
  & ([scriptblock]::Create((irm https://opensquad-ai.github.io/opensquad/install.ps1))) -Version 0.9.0

  Installs the `opensquad` command into an isolated uv-managed environment
  under your user profile. No administrator rights required.
#>
[CmdletBinding()]
param(
    [string]$Version = $env:OPENSQUAD_VERSION,
    [string]$Python = $env:OPENSQUAD_PYTHON,
    [switch]$Uninstall,
    [switch]$DryRun
)

$Package = "opensquad"
$Cli = "opensquad"
if (-not $Python) { $Python = "3.12" }
$UvInstallUrl = if ($env:OPENSQUAD_UV_INSTALL_URL) { $env:OPENSQUAD_UV_INSTALL_URL } else { "https://astral.sh/uv/install.ps1" }

function Write-Info { param([string]$Message) Write-Host "[OK] $Message" -ForegroundColor Green }
function Write-Warn { param([string]$Message) Write-Host "[WARN] $Message" -ForegroundColor Yellow }
function Write-Step { param([string]$Message) Write-Host ""; Write-Host $Message -ForegroundColor Cyan }
function Fail { param([string]$Message) throw $Message }

if ($PSVersionTable.PSVersion.Major -lt 6) {
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch {
        Write-Verbose "Could not enable TLS 1.2: $_"
    }
}

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $candidates = @()
    if ($env:UV_INSTALL_DIR) { $candidates += (Join-Path $env:UV_INSTALL_DIR "uv.exe") }
    $candidates += (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
    $candidates += (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Install-Uv {
    Write-Step "Installing uv"
    if ($DryRun) {
        Write-Host "  would run: irm $UvInstallUrl | iex"
        return
    }
    $installer = Invoke-RestMethod -Uri $UvInstallUrl -UseBasicParsing
    Invoke-Expression $installer
}

function Invoke-Step {
    param([string]$Exe, [string[]]$Arguments)
    $display = "$Exe $($Arguments -join ' ')"
    if ($DryRun) {
        Write-Host "  would run: $display"
        return
    }
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $display"
    }
}

$spec = $Package
if ($Version) { $spec = "$Package==$Version" }

if ($Uninstall) {
    $uv = Find-Uv
    if (-not $uv) { Fail "uv is not installed; nothing to uninstall." }
    Write-Step "Removing $Package"
    Invoke-Step $uv @("tool", "uninstall", $Package)
    if (-not $DryRun) { Write-Info "Removed the $Cli CLI." }
    return
}

Write-Step "[1/3] Locating uv"
$uv = Find-Uv
if (-not $uv) {
    Write-Warn "uv not found; installing it first (https://docs.astral.sh/uv/)"
    Install-Uv
    $uv = Find-Uv
    if (-not $uv) {
        if ($DryRun) {
            Write-Host "  would run: uv tool install --upgrade $spec --python $Python"
            return
        }
        Fail "uv was installed but cannot be found. Open a new terminal and re-run the installer."
    }
}
Write-Info "uv: $uv"

if (-not $DryRun) {
    & $uv tool --help *> $null
    if ($LASTEXITCODE -ne 0) { Fail "This uv is too old for 'uv tool'. Run: $uv self update" }
}

Write-Step "[2/3] Installing $Package"
if ($DryRun) {
    Write-Host "  would run: $uv tool install --upgrade $spec --python $Python"
} else {
    try {
        Invoke-Step $uv @("tool", "install", "--upgrade", $spec, "--python", $Python)
    } catch {
        Fail "Install failed. On a slow network retry with a mirror, e.g. `$env:UV_DEFAULT_INDEX='https://pypi.tuna.tsinghua.edu.cn/simple'"
    }
}

$binDir = $null
if (-not $DryRun) {
    $binDir = (& $uv tool dir --bin | Select-Object -First 1)
    if ($binDir) { $binDir = $binDir.Trim() }
}
if (-not $binDir) {
    $binDir = Join-Path $env:USERPROFILE ".local\bin"
}
$cliPath = Join-Path $binDir "$Cli.exe"

Write-Step "[3/3] Verifying"
if ($DryRun) {
    Write-Host "  would run: $cliPath --version"
} elseif (Test-Path -LiteralPath $cliPath) {
    & $cliPath --version
    if ($LASTEXITCODE -ne 0) { Write-Warn "'$cliPath --version' returned $LASTEXITCODE. Try '$cliPath doctor'." }
} else {
    $cmd = Get-Command $Cli -ErrorAction SilentlyContinue
    if ($cmd) {
        & $cmd.Source --version
    } else {
        Write-Warn "Installed, but the $Cli shim was not found in $binDir."
    }
}

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$seen = ("$machinePath;$userPath" -split ';') | Where-Object { $_ -and $_.TrimEnd('\') -ieq $binDir.TrimEnd('\') }
if (-not $seen) {
    Write-Warn "$binDir is not on your PATH yet."
    Write-Host "  uv's installer usually adds it. Otherwise add it under System Properties > Environment Variables, then open a new terminal."
    Write-Host "  You can also run it now with the full path: $cliPath"
}

Write-Host ""
Write-Host "Next steps:"
Write-Host "  $Cli init      # create a workspace (default: ~\.opensquad\workspace)"
Write-Host "  $Cli web       # start services and open the Web UI"
Write-Host "  $Cli doctor    # diagnose the local install"
Write-Host ""
Write-Host "Upgrade later:  $Cli update   (or: uv tool upgrade $Package)"
Write-Host "Uninstall:      & ([scriptblock]::Create((irm https://opensquad-ai.github.io/opensquad/install.ps1))) -Uninstall"
