#Requires -Version 5.1
<#
.SYNOPSIS
  在 NUC9（跑 Jellyfin 的那台 Windows 机）上部署 dvpack serve，**缓存落在 NUC9 的卷上**。

.DESCRIPTION
  为什么做这个：打包缓存（每部 4K DV 片 5~15GB，整库下来几十 GB）原先落在 Mac 的
  `_out/` 下，把 Mac 的盘吃到 99%（926GB 盘只剩 7GB），连带 dvpack 自己的 jfpack 测试
  全部 507。搬到 NUC9 之后：
    · 缓存写在 NUC9 本机卷 → 打包是本地盘写，不再抢 Mac 的盘；
    · 源从**同机** Jellyfin 取（127.0.0.1:8096）→ 不走 LAN 一跳，更快；
    · Apple TV 直连 NUC9:8899 → Mac 完全不在这条链路上（dvplay 的 pack host 改填 NUC9 的 IP）。

  用法（管理员 PowerShell，在 NUC9 上）：
      powershell -ExecutionPolicy Bypass -File scripts\nuc9-serve.ps1
      powershell -ExecutionPolicy Bypass -File scripts\nuc9-serve.ps1 -CacheRoot "\\DH-NUC9\movie2\_dvpack_cache"
      powershell -ExecutionPolicy Bypass -File scripts\nuc9-serve.ps1 -UninstallTask

  前提：仓库已整目录放到 C:\dvpack（可用 dvpack-nuc9.zip 解包）。
  路径别带空格：计划任务的 /TR quoting 很脆，短路径最稳。
#>
[CmdletBinding()]
param(
    [string] $RepoRoot = "C:\dvpack",
    [string] $CacheRoot = "C:\dvpack\cache",
    [int]    $Port = 8899,
    [string] $TaskName = "dvpack-serve",
    [switch] $UninstallTask,
    [switch] $NoAutostart
)

$ErrorActionPreference = "Stop"

function Info([string] $m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Ok([string] $m)   { Write-Host "  [ok] $m" -ForegroundColor Green }
function Warn([string] $m) { Write-Host "  [!!] $m" -ForegroundColor Yellow }

if ($UninstallTask) {
    schtasks /Delete /TN $TaskName /F | Out-Null
    Write-Host "已删除计划任务 $TaskName"
    exit 0
}

if ($RepoRoot -match "\s") { throw "仓库路径带空格（$RepoRoot）：计划任务 quoting 会崩，挪到 C:\dvpack 这类短路径" }
if (-not (Test-Path (Join-Path $RepoRoot "pyproject.toml"))) {
    throw "仓库根没找到 pyproject.toml：$RepoRoot（先把 dvpack-nuc9.zip 解到 C:\dvpack）"
}
$RepoRoot = (Resolve-Path $RepoRoot).Path
Push-Location $RepoRoot
try {
    Info "仓库根：$RepoRoot"

    # ---------- 1. uv + venv ----------
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Info "装 uv"
        irm https://astral.sh/uv/install.ps1 | iex
        $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv 装完仍不在 PATH，重开终端再跑" }
    }
    if (-not (Test-Path ".venv\Scripts\python.exe")) {
        Info "建 .venv（uv 按 requires-python 拉 3.11+）"
        uv venv
    }
    uv pip install -e . | Out-Null
    $Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    & $Py -c "import sys, dvpack; print('  [ok] dvpack @', dvpack.__file__, '| py', sys.version.split()[0])"

    # ---------- 2. ffmpeg（Windows 版） ----------
    $ff = Join-Path $RepoRoot "tools\ffmpeg\bin\ffmpeg.exe"
    if (-not (Test-Path $ff)) {
        $ffUrl = "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip"
        Warn "tools\ffmpeg\bin\ffmpeg.exe 不在，从 GitHub 下载 win64 版"
        $work = Join-Path $env:TEMP ("dvpack-ff-" + [Guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $work | Out-Null
        $ProgressPreference = "SilentlyContinue"
        Invoke-WebRequest -Uri $ffUrl -OutFile (Join-Path $work "p.zip") -UseBasicParsing
        Expand-Archive -Path (Join-Path $work "p.zip") -DestinationPath (Join-Path $work "x") -Force
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ff) | Out-Null
        foreach ($name in @("ffmpeg.exe", "ffprobe.exe")) {
            $hit = Get-ChildItem -Path (Join-Path $work "x") -Recurse -Filter $name | Select-Object -First 1
            if ($hit) { Copy-Item $hit.FullName (Join-Path $RepoRoot "tools\ffmpeg\bin\$name") -Force }
        }
        Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (-not (Test-Path $ff)) { throw "ffmpeg.exe 没就位：$ff" }
    Ok "ffmpeg：$ff"

    # ---------- 3. 缓存根 ----------
    New-Item -ItemType Directory -Force -Path $CacheRoot | Out-Null
    $free = (Get-PSDrive -Name ((Split-Path -Qualifier $CacheRoot).TrimEnd(":")) -ErrorAction SilentlyContinue)
    Ok "缓存根：$CacheRoot"
    if ($free) { Write-Host "        卷剩余：{0:N1} GB" -f ($free.Free / 1GB) }

    # ---------- 4. 启动器（带监督循环 + 两个关键环境变量） ----------
    $Launcher = Join-Path $RepoRoot "run-serve-nuc9.ps1"
    $body = @"
# dvpack serve 启动器（scripts\nuc9-serve.ps1 生成；计划任务与手动起都用它）
# 监督循环：serve 崩了就 10 秒后拉起（容器/服务类进程必须有这层）。
`$ErrorActionPreference = "Continue"
`$env:PYTHONUNBUFFERED = "1"
# serve 与 Jellyfin 同机 → 源走 127.0.0.1，必须显式放行回环（默认只放行 RFC1918）。
`$env:DVPACK_ALLOW_LOOPBACK_SRC = "1"
# 磁盘闸：缓存卷上至少留这么多 GB 才继续打包（默认 24）。
`$env:DVPACK_MIN_FREE_GB = "6"
`$log = Join-Path "$RepoRoot" "logs"
New-Item -ItemType Directory -Force -Path `$log | Out-Null
Set-Location "$RepoRoot"
while (`$true) {
    & "$Py" -u -m dvpack serve "$CacheRoot" --port $Port --host 0.0.0.0 2>&1 |
        Out-File -FilePath (Join-Path `$log "serve.log") -Append -Encoding utf8
    Write-Host ("[serve] 退出，10 秒后重启")
    Start-Sleep -Seconds 10
}
"@
    Set-Content -Path $Launcher -Value $body -Encoding UTF8
    Ok "启动器：$Launcher"

    # ---------- 5. 计划任务 ----------
    if (-not $NoAutostart) {
        schtasks /Create /TN $TaskName /SC ONLOGON /RL LIMITED /F /TR "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File $Launcher" | Out-Null
        Ok "计划任务 $TaskName 已建（登录即起，崩了由启动器监督循环拉起）"
    }

    # ---------- 6. 防火墙 ----------
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($isAdmin) {
        if (-not (Get-NetFirewallRule -DisplayName "dvpack tcp $Port" -ErrorAction SilentlyContinue)) {
            New-NetFirewallRule -DisplayName "dvpack tcp $Port" -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
        }
        Ok "防火墙已放行入站 tcp/$Port"
    } else {
        Warn "非管理员，没建防火墙规则。Apple TV 连不上时用管理员跑："
        Write-Host "      New-NetFirewallRule -DisplayName 'dvpack tcp $Port' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow"
    }

    # ---------- 7. 起一份 + 自检 ----------
    Start-Process -FilePath "powershell" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", $Launcher) -WorkingDirectory $RepoRoot
    Start-Sleep -Seconds 6
    $healthy = $false
    try {
        Invoke-WebRequest -Uri "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 5 | Out-Null
        $healthy = $true
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 404) { $healthy = $true }
    }
    if ($healthy) { Ok "自检通过：http://127.0.0.1:$Port/ 有响应（404 是正常的，dvpack 只认具体路径）" }
    else { Warn "自检没通：看 $RepoRoot\logs\serve.log" }

    # ---------- 8. 收尾：告诉 dvplay 该填什么 ----------
    $ips = Get-NetIPAddress -AddressFamily IPv4 |
        Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
        Select-Object -ExpandProperty IPAddress
    Write-Host ""
    Info "dvplay（Apple TV）里把 pack host 改成下面任一地址："
    foreach ($ip in $ips) { Write-Host "    http://$ip`:$Port" }
    Write-Host ""
    Info "Jellyfin 在同机时，dvplay 里的 Jellyfin 地址建议仍填这台机的局域网 IP"
    Write-Host "    （$($ips -join ', ')）——填 127.0.0.1 会指到 Apple TV 自己。"
    Write-Host ""
    Info "日志：$RepoRoot\logs\serve.log"
}
finally { Pop-Location }
