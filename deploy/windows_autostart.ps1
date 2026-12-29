<#
.SYNOPSIS
    Manage Windows hidden boot autostart for WeChat Agent Bridge (zero files on C:\).
.EXAMPLE
    .\deploy\windows_autostart.ps1 -Action install
    .\deploy\windows_autostart.ps1 -Action status
    .\deploy\windows_autostart.ps1 -Action restart
    .\deploy\windows_autostart.ps1 -Action stop
    .\deploy\windows_autostart.ps1 -Action uninstall
    .\deploy\windows_autostart.ps1 -Action logs
#>
param(
    [ValidateSet("install", "uninstall", "start", "stop", "restart", "status", "logs")]
    [string]$Action = "install"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$ServiceScript = Join-Path $ProjectRoot "deploy\windows_service.py"
$LogDir = Join-Path $ProjectRoot "data\logs"
$LogFile = Join-Path $LogDir "bridge.log"
$WatchdogPidFile = Join-Path $LogDir "watchdog.pid"
$BridgePidFile = Join-Path $LogDir "bridge.pid"
$StopSentinel = Join-Path $LogDir ".stop"
$RegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$RegName = "WeChatAgentBridge"
$RunValue = "`"$VenvPythonW`" `"$ServiceScript`""
$StatusUrl = "http://127.0.0.1:8765/api/status"

function Stop-PidFromFile([string]$Path) {
    if (Test-Path $Path) {
        $raw = (Get-Content -Path $Path -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($raw -match '^\d+$') {
            $proc = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
            if ($proc) {
                & taskkill.exe /PID $proc.Id /T /F 2>$null | Out-Null
            }
        }
        Remove-Item -Path $Path -Force -ErrorAction SilentlyContinue
    }
}

function Stop-BridgeService {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
    Set-Content -Path $StopSentinel -Value "stop" -Encoding ASCII
    Stop-PidFromFile $WatchdogPidFile
    Stop-PidFromFile $BridgePidFile

    # Also clean up any stray Python/bridge processes running windows_service.py or wechat_agent_bridge
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.Name -in @("python.exe", "pythonw.exe", "wechat-bridge.exe")) -and
        $_.CommandLine -and (
            $_.CommandLine -like "*windows_service.py*" -or
            $_.CommandLine -like "*wechat_agent_bridge*" -or
            $_.CommandLine -like "*wechat-bridge*"
        ) -and $_.ProcessId -ne $PID
    }
    foreach ($p in $procs) {
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }

    Start-Sleep -Milliseconds 600
    Remove-Item -Path $StopSentinel -Force -ErrorAction SilentlyContinue
    Write-Host "[OK] WeChat Agent Bridge stopped."
}

function Start-BridgeService {
    if (-not (Test-Path $VenvPythonW)) {
        throw "pythonw.exe not found at $VenvPythonW"
    }
    if (-not (Test-Path $ServiceScript)) {
        throw "Service script not found at $ServiceScript"
    }
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
    Remove-Item -Path $StopSentinel -Force -ErrorAction SilentlyContinue

    Start-Process -FilePath $VenvPythonW -ArgumentList "`"$ServiceScript`"" -WorkingDirectory $ProjectRoot -WindowStyle Hidden

    $ready = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $st = Invoke-RestMethod -Uri $StatusUrl -TimeoutSec 2
            $ready = $true
            Write-Host "[OK] WeChat Agent Bridge is running (http://127.0.0.1:8765)"
            Write-Host "     connection_state : $($st.connection_state)"
            Write-Host "     default_backend  : $($st.default_backend)"
            Write-Host "     antigravity      : $($st.backends.antigravity)"
            if ($st.bound_user_id) {
                Write-Host "     bound_user_id    : $($st.bound_user_id)"
            }
            break
        } catch {
            # Still booting
        }
    }
    if (-not $ready) {
        Write-Warning "Service launched, but health endpoint did not respond within 10s. Check logs: $LogFile"
    }
}

function Format-LivePid([string]$Path) {
    if (-not (Test-Path $Path)) { return "(none)" }
    $raw = (Get-Content -Path $Path -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($raw -match '^\d+$') {
        $proc = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
        if ($proc) { return "$raw (running)" }
        return "$raw (not running)"
    }
    return "(none)"
}

function Show-Status {
    $regItem = Get-ItemProperty -Path $RegPath -Name $RegName -ErrorAction SilentlyContinue
    if ($regItem) {
        Write-Host "Autostart (HKCU\...\Run): ENABLED"
        Write-Host "  Command: $($regItem.$RegName)"
    } else {
        Write-Host "Autostart (HKCU\...\Run): DISABLED"
    }

    Write-Host "Watchdog PID: $(Format-LivePid $WatchdogPidFile)"
    Write-Host "Bridge   PID: $(Format-LivePid $BridgePidFile)"
    Write-Host "Log File    : $LogFile"

    try {
        $st = Invoke-RestMethod -Uri $StatusUrl -TimeoutSec 3
        Write-Host "HTTP Status : ONLINE ($StatusUrl)"
        Write-Host "  connection_state : $($st.connection_state)"
        Write-Host "  default_backend  : $($st.default_backend)"
        Write-Host "  antigravity      : $($st.backends.antigravity)"
        Write-Host "  bound_user_id    : $($st.bound_user_id)"
        if ($st.last_error) {
            Write-Host "  last_error       : $($st.last_error)"
        }
    } catch {
        Write-Host "HTTP Status : OFFLINE"
    }
}

switch ($Action) {
    "install" {
        Stop-BridgeService
        Set-ItemProperty -Path $RegPath -Name $RegName -Value $RunValue
        Write-Host "[OK] Registered Windows autostart: $RegPath\$RegName"
        Start-BridgeService
    }
    "uninstall" {
        Remove-ItemProperty -Path $RegPath -Name $RegName -ErrorAction SilentlyContinue
        Write-Host "[OK] Removed Windows autostart entry."
        Stop-BridgeService
    }
    "start" {
        Start-BridgeService
    }
    "stop" {
        Stop-BridgeService
    }
    "restart" {
        Stop-BridgeService
        Start-BridgeService
    }
    "status" {
        Show-Status
    }
    "logs" {
        if (Test-Path $LogFile) {
            Get-Content -Path $LogFile -Tail 60 -Encoding UTF8
        } else {
            Write-Host "No log file yet at $LogFile"
        }
    }
}
