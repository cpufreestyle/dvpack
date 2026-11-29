#Requires -Version 5.1
<#
.SYNOPSIS
  NUC9 上的一次性修复：把 Jellyfin 容器拉起来 + 自检 + 装上看门狗计划任务。

.DESCRIPTION
  2026-11-29 的现场：Jellyfin 容器已停，但 Windows 上 Docker 的端口代理还挂着 8096 →
  **端口能连、HTTP 一个字节不回** → 网页能打开、连不上、登录必然失败。
  （SMB/RDP/IIS 都正常，说明主机活着、只有容器死了。）

  这个脚本做三件事：
    1. 找到 jellyfin 容器并重启（名字不完全匹配也能找到）；
    2. 用 HTTP 探针自检（探内容，不只探端口——今天这种形态只探端口会误判成健康）；
    3. 把看门狗装成计划任务（每 10 分钟一次，探不到活的 HTTP 就自动重启容器）。

  在 NUC9 上用管理员 PowerShell 跑：
      powershell -ExecutionPolicy Bypass -File scripts\nuc9-repair-jellyfin.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\nuc9-repair-jellyfin.ps1 -RepoRoot C:\dvpack
#>
[CmdletBinding()]
param(
    [string] $RepoRoot = (Split-Path -Parent $PSScriptRoot),
    [string] $ContainerHint = "jellyfin",
    [string] $Url = "http://127.0.0.1:8096/System/Info/Public",
    [int]    $TimeoutSec = 8,
    [switch] $SkipWatchdog
)

$ErrorActionPreference = "Continue"

function Info([string] $m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Ok([string] $m)   { Write-Host "  [ok] $m" -ForegroundColor Green }
function Warn([string] $m) { Write-Host "  [!!] $m" -ForegroundColor Yellow }

function Test-Jellyfin {
    # 端口 + 内容两步都要过
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect("127.0.0.1", 8096, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutSec * 1000)) { $tcp.Close(); return "端口不通" }
        $tcp.EndConnect($iar); $tcp.Close()
    } catch { return "端口不通：$($_.Exception.Message)" }
    try {
        $rsp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec
        if ($rsp.StatusCode -ne 200) { return "HTTP $($rsp.StatusCode)" }
        if ($rsp.Content -notmatch "Version") { return "回话不是 Jellyfin 的 JSON" }
        return $null
    } catch { return "HTTP 无响应：$($_.Exception.Message)" }
}

# ---------- 1. 找容器 ----------
Info "查容器"
$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) { throw "找不到 docker 命令：Docker Desktop 没装，或没在 PATH 里（重启 Docker Desktop 后再试）" }
$all = (& docker ps -a --format "{{.Names}}|{{.Status}}|{{.Image}}" 2>&1) -join "`n"
Write-Host $all
$target = $null
foreach ($line in ($all -split "`n")) {
    if ($line -match "^([^|]+)\|([^|]+)\|(.+)$") {
        $name = $Matches[1].Trim(); $status = $Matches[2].Trim(); $image = $Matches[3].Trim()
        if ($name -match $ContainerHint -or $image -match $ContainerHint) { $target = $name; break }
    }
}
if (-not $target) { throw "没找到名字/镜像里带 '$ContainerHint' 的容器；上面是 docker ps -a 的输出" }
Ok "目标容器：$target"

# ---------- 2. 重启 ----------
Info "重启容器 $target"
& docker restart $target 2>&1 | ForEach-Object { Write-Host "    $_" }
Start-Sleep -Seconds 12
$why = Test-Jellyfin
if ($why) {
    Warn "重启后仍不健康：$why"
    Warn "看容器日志：docker logs --tail 100 $target"
    Warn "若是数据卷/权限问题，日志里会有 mount/permission 之类的话"
} else {
    Ok "Jellyfin 已恢复（HTTP 探针通过）"
}

# ---------- 3. 看门狗 ----------
if (-not $SkipWatchdog) {
    Info "装看门狗计划任务"
    $watch = Join-Path $RepoRoot "scripts\jellyfin-watch.ps1"
    if (-not (Test-Path $watch)) {
        $watch = Join-Path $PSScriptRoot "jellyfin-watch.ps1"
    }
    if (-not (Test-Path $watch)) {
        Warn "找不到 jellyfin-watch.ps1（仓库里 scripts\ 下），跳过看门狗"
    } else {
        $logDir = Join-Path $RepoRoot "logs"
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        & powershell -NoProfile -ExecutionPolicy Bypass -File $watch -InstallTask -LogPath (Join-Path $logDir "jellyfin-watch.log")
        Ok "计划任务 jellyfin-watch 已建（每 10 分钟自检，坏了自动重启容器）"
    }
}

Write-Host ""
Info "外部自检（在这台机上跑不通是正常的，从别的机器跑）："
Write-Host "    curl http://127.0.0.1:8096/System/Info/Public"
