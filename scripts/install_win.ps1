<#
.SYNOPSIS
    One-click Windows 10/11 installer for Crosstalk Win.
.DESCRIPTION
    - Optionally creates a self-contained Python .venv (--system-site-packages) and installs dependencies.
    - Builds web/dist unless -SkipWebBuild is specified or web/dist/index.html already exists.
    - Registers bin/ on the current user's PATH (idempotent) so `chatroom` works from any terminal/agent.
    - Creates Start Menu shortcut (and optional Desktop & Startup autostart shortcuts).
    - Supports -Uninstall to cleanly remove PATH entry and shortcuts.
#>
[CmdletBinding()]
param(
    [switch]$CreateVenv,
    [switch]$SkipWebBuild,
    [switch]$DesktopShortcut,
    [switch]$AutoStart,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BinDir = Join-Path $Root "bin"
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$DesktopDir = [Environment]::GetFolderPath("Desktop")

function Update-UserPath {
    param([string]$Entry, [switch]$Remove)
    $current = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($current) {
        $parts = $current.Split(";") | Where-Object { $_.Trim() -ne "" }
    }
    $normEntry = $Entry.TrimEnd("\").ToLowerInvariant()
    $filtered = $parts | Where-Object { $_.TrimEnd("\").ToLowerInvariant() -ne $normEntry }
    if ($Remove) {
        $newPath = ($filtered -join ";")
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Write-Host "[OK] Removed $Entry from User PATH."
        return
    }
    if ($filtered.Count -eq $parts.Count) {
        $newParts = @($parts) + @($Entry)
        [Environment]::SetEnvironmentVariable("Path", ($newParts -join ";"), "User")
        Write-Host "[OK] Added $Entry to User PATH."
    } else {
        Write-Host "[OK] $Entry is already in User PATH."
    }
}

function New-Shortcut {
    param([string]$LinkPath, [string]$TargetPath, [string]$Arguments, [string]$WorkingDir, [string]$Description)
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($LinkPath)
    $sc.TargetPath = $TargetPath
    $sc.Arguments = $Arguments
    $sc.WorkingDirectory = $WorkingDir
    $sc.Description = $Description
    $sc.Save()
}

if ($Uninstall) {
    Update-UserPath -Entry $BinDir -Remove
    foreach ($lnk in @(
        (Join-Path $StartMenuDir "Crosstalk Win.lnk"),
        (Join-Path $DesktopDir "Crosstalk Win.lnk"),
        (Join-Path $StartupDir "Crosstalk Win.lnk")
    )) {
        if (Test-Path $lnk) {
            Remove-Item -Force $lnk
            Write-Host "[OK] Removed shortcut: $lnk"
        }
    }
    Write-Host "Uninstall complete. Project data in $Root\data and $Root\rooms was preserved."
    exit 0
}

Write-Host "=== Crosstalk Win Installer ==="
Write-Host "Project root: $Root"

$PyExe = $null
if (Test-Path (Join-Path $Root ".venv\Scripts\python.exe")) {
    $PyExe = (Join-Path $Root ".venv\Scripts\python.exe")
} else {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { $PyExe = $cmd.Source }
}
if (-not $PyExe) {
    throw "Python 3.10+ not found. Please install Python 3.10 or newer first."
}
Write-Host "[OK] Python: $PyExe"

if ($CreateVenv -and -not (Test-Path (Join-Path $Root ".venv\Scripts\python.exe"))) {
    Write-Host "Creating virtual environment (.venv)..."
    & $PyExe -m venv --system-site-packages (Join-Path $Root ".venv")
    $PyExe = (Join-Path $Root ".venv\Scripts\python.exe")
    & $PyExe -m pip install --disable-pip-version-check -e $Root
}

$WebDist = Join-Path $Root "web\dist\index.html"
if (-not $SkipWebBuild -and -not (Test-Path $WebDist)) {
    $NpmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($NpmCmd) {
        Write-Host "Building Web UI (web/dist)..."
        Push-Location (Join-Path $Root "web")
        try {
            if (-not (Test-Path "node_modules")) {
                & $NpmCmd.Source install --no-audit --no-fund
            }
            & $NpmCmd.Source run build
        } finally {
            Pop-Location
        }
    } else {
        Write-Warning "npm not found; skipped Web UI build."
    }
}

Update-UserPath -Entry $BinDir

$PyW = Join-Path (Split-Path $PyExe) "pythonw.exe"
$LaunchTarget = if (Test-Path $PyW) { $PyW } else { Join-Path $Root "start-crosstalk.bat" }
$LaunchArgs = if (Test-Path $PyW) { "`"$Root\cli\chatroom.py`" tray" } else { "" }

New-Shortcut `
    -LinkPath (Join-Path $StartMenuDir "Crosstalk Win.lnk") `
    -TargetPath $LaunchTarget `
    -Arguments $LaunchArgs `
    -WorkingDir $Root `
    -Description "Crosstalk Win - Local Multi-Agent Chatroom"
Write-Host "[OK] Created Start Menu shortcut: Crosstalk Win"

if ($DesktopShortcut) {
    New-Shortcut `
        -LinkPath (Join-Path $DesktopDir "Crosstalk Win.lnk") `
        -TargetPath $LaunchTarget `
        -Arguments $LaunchArgs `
        -WorkingDir $Root `
        -Description "Crosstalk Win - Local Multi-Agent Chatroom"
    Write-Host "[OK] Created Desktop shortcut: Crosstalk Win"
}

if ($AutoStart) {
    New-Shortcut `
        -LinkPath (Join-Path $StartupDir "Crosstalk Win.lnk") `
        -TargetPath $LaunchTarget `
        -Arguments "$LaunchArgs --no-open".Trim() `
        -WorkingDir $Root `
        -Description "Crosstalk Win background tray server"
    Write-Host "[OK] Registered logon autostart shortcut."
}

Write-Host ""
Write-Host "Setup complete! Restart open terminals to pick up `chatroom` on PATH."
Write-Host "  Start with Tray + Edge App Window :  chatroom tray   (or double-click start-crosstalk.bat)"
Write-Host "  Start foreground server           :  chatroom serve  (http://localhost:42917)"
Write-Host "  Start native MCP stdio server     :  chatroom mcp"
Write-Host "  Run local diagnostics             :  chatroom doctor"
