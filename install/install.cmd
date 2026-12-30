@echo off
setlocal
rem OpenSquad CLI installer for Windows (CMD wrapper).
rem curl -fsSL https://opensquad-ai.github.io/opensquad/install.cmd -o install.cmd && install.cmd

set "URL=https://opensquad-ai.github.io/opensquad/install.ps1"
set "PSEXE=powershell"
where pwsh >nul 2>nul && set "PSEXE=pwsh"

%PSEXE% -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; $s = Invoke-RestMethod -Uri '%URL%' -UseBasicParsing; & ([scriptblock]::Create($s)) %*"
exit /b %errorlevel%
