param(
    [string]$BinDir = (Join-Path $HOME ".local\bin")
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvExe = Join-Path $RepoRoot ".venv\Scripts\mailsender.exe"

if (-not (Test-Path $VenvExe)) {
    throw "Expected virtualenv CLI at $VenvExe. Run 'pip install -e .[dev]' inside .venv first."
}

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

# Convert C:\VSCode\mailAutomation -> /c/VSCode/mailAutomation for Git Bash and /mnt/c/... for WSL
$DriveLetter = $VenvExe.Substring(0, 1).ToLowerInvariant()
$UnixRest = $VenvExe.Substring(2).Replace("\", "/")
$GitBashExe = "/$DriveLetter$UnixRest"
$WslExe = "/mnt/$DriveLetter$UnixRest"

$BashScript = @"
#!/usr/bin/env bash
set -euo pipefail

if [ -x "$GitBashExe" ]; then
  exec "$GitBashExe" "`$@"
elif [ -x "$WslExe" ]; then
  exec "$WslExe" "`$@"
else
  echo "mailsender: executable not found at $VenvExe" >&2
  exit 1
fi
"@ -replace "`r`n", "`n"

$BashTarget = Join-Path $BinDir "mailsender"
[System.IO.File]::WriteAllText($BashTarget, $BashScript, [System.Text.UTF8Encoding]::new($false))

$CmdScript = "@echo off`r`n`"$VenvExe`" %*`r`n"
$CmdTarget = Join-Path $BinDir "mailsender.cmd"
[System.IO.File]::WriteAllText($CmdTarget, $CmdScript, [System.Text.UTF8Encoding]::new($false))

Write-Host "Installed bash launcher: $BashTarget"
Write-Host "Installed cmd/PowerShell launcher: $CmdTarget"
