#Requires -Version 5.1
<#
.SYNOPSIS
  Jellyfin 容器自愈：探不到活的 HTTP 就把容器重启。

.DESCRIPTION
  放 NUC9（跑 Jellyfin 容器的那台 Windows 机）上，用计划任务定时跑。

  为什么需要它：Jellyfin 容器在这台机器上**反复挂**（交接记录里至少 3 次）。
  挂的表现不总是「端口不通」，还有今天这种更隐蔽的：
  **8096 端口照常 accept，但 HTTP 一个字节都不回**（容器已停，Windows 上 Docker 的
  端口代理还挂着）→ 网页能打开、连不上、登录必然失败。
  所以光探「端口通不通」不够，必须探 **HTTP 是否真的回话**。

  判定：连续 N 次探测拿不到合法的 /System/Info/Public JSON → 重启容器。
  探测用短超时（8s），整体不超过 30s，不会在任务里长时间挂着。

.EXAMPLE
  # 手动跑一次看看
  powershell -ExecutionPolicy Bypass -File scripts\jellyfin-watch.ps1

.EXAMPLE
  # 建计划任务（每 10 分钟一次）
  powershell -ExecutionPolicy Bypass -File scripts\jellyfin-watch.ps1 -InstallTask
#>
[CmdletBinding()]
param(
    [string] $Container = "jellyfin",
    [string] $Url       = "http://127.0.0.1:8096/System/Info/Public",
    [int]    $Failures  = 2,
    [int]    $TimeoutSec = 8,
    [string] $LogPath   = "C:\dvpack\logs\jellyfin-watch.log",
    [switch] $InstallTask,
    [switch] $UninstallTask
)

$ErrorActionPreference = "Continue"
$TaskName = "jellyfin-watch"

function Log([string] $m) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
    Write-Host $line
    try {
        $dir = Split-Path -Parent $LogPath
        if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
        Add-Content -Path $LogPath -Value $line -Encoding UTF8
    } catch { }
}

function Probe-Jellyfin {
    # 用 TCP 探端口 + HTTP 探内容，两步都要过：
    #   端口通但 HTTP 不回话 = 今天这种「代理还挂着、容器已死」的形态，
    #   只探端口会误判成健康。
    $uri = [Uri]$Url
    $hostName = $uri.Host
    $port = if ($uri.Port -gt 0) { $uri.Port } else { 80 }
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect($hostName, $port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutSec * 1000)) { $tcp.Close(); return "端口不通" }
        $tcp.EndConnect($iar)
        $tcp.Close()
    } catch {
        return "端口不通：$($_.Exception.Message)"
    }

    try {
        $rsp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec
        if ($rsp.StatusCode -ne 200) { return "HTTP $($rsp.StatusCode)" }
        if ($rsp.Content -notmatch "Version") { return "HTTP 回话但内容不是 Jellyfin 的 JSON" }
        return $null
    } catch {
        # 超时 / 连接被重置 —— 端口通着但不回话，就是这种
        return "HTTP 无响应：$($_.Exception.Message)"
    }
}

if ($UninstallTask) {
    schtasks /Delete /TN $TaskName /F | Out-Null
    Log "已删除计划任务 $TaskName"
    exit 0
}

if ($InstallTask) {
    $self = $MyInvocation.MyCommand.Path
    $cmd = "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$self`""
    schtasks /Create /TN $TaskName /SC MINUTE /MO 10 /RL LIMITED /F /TR $cmd | Out-Null
    Log "已建计划任务 $TaskName（每 10 分钟一次）"
    exit 0
}

$bad = 0
for ($i = 1; $i -le $Failures; $i++) {
    $why = Probe-Jellyfin
    if (-not $why) {
        Log "Jellyfin 正常（第 $i 次探测）"
        exit 0
    }
    Log "探测失败（$i/$Failures）：$why"
    if ($i -lt $Failures) { Start-Sleep -Seconds 3 }
}

Log "连续 $Failures 次探测失败 → 重启容器 $Container"
try {
    $state = (& docker ps -a --filter "name=$Container" --format "{{.Names}} {{.Status}}" 2>&1) -join " | "
    Log "docker ps：$state"
    & docker restart $Container 2>&1 | ForEach-Object { Log "docker：$_" }
    Start-Sleep -Seconds 12
    $why = Probe-Jellyfin
    if ($why) {
        Log "重启后仍不健康：$why"
        Log "建议看容器日志：docker logs --tail 100 $Container"
        exit 1
    }
    Log "重启后已恢复"
    exit 0
} catch {
    Log "重启失败：$($_.Exception.Message)"
    exit 1
}
