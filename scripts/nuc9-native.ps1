#Requires -Version 5.1
<#
.SYNOPSIS
# ⚠️ 空间现实（2026-11-29）：片库 376.9GB、NUC9 的 D 盘只剩 57GB，53 部待修片的独立
#    产物要 314GB —— **独立产物目录在当前这台 NUC9 上放不下**。
#    要跑全量请用 scripts\nuc9-fix-inplace.py（就地替换：路径不变 → 电视书签不断）。
#    本脚本是「独立产物目录」那条路的通用实现，适合片库盘更大或只出几部试验片。

  NUC9（片库主机）上跑「电视原生播放器」链路的出片脚本：审计 → 空间预检 → 出片。

.DESCRIPTION
  在存放 movie2 的那台机器上执行（本仓库部署在 NUC9 时用）。三件事：

  1. audit  ：只读扫一遍片库，按电视原生播放器的口径分类（谁要修、谁已合规），
              并打印整批空间预算（要腾多少 GB、目标卷还剩多少）。
  2. native ：对判定为 fix 的片子重封装成 moov 前置的单个 MP4（-c copy 不重编码），
              产物落在 **movie2 内部的子目录**，原片一律不动。
  3. 提示   ：产物路径、电视端怎么验。

  为什么产物要落在 movie2 内部：
    - 电视媒体中心只保存了 movie2 这一个 SMB 入口，产物在别处电视根本看不到；
    - 电视的书签键是文件的**绝对路径**（toFileUri），产物落在片库里路径才稳定，
      书签才对得上，「断点继续播」才成立。

  前提：movie2 已映射成本机路径。UNC 形式（\\192.168.1.68\movie2）也行，
  但要先能访问；用 -MapShare 可以让脚本顺手 net use 映射一个盘符。

.EXAMPLE
  # 先只审计，看谁要修、要腾多少 GB（不动任何文件）
  powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 -Movie2Root Z:\movie2 -AuditOnly

.EXAMPLE
  # 审计后出前 3 部
  powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 -Movie2Root Z:\movie2 -Limit 3

.EXAMPLE
  # UNC 路径 + 顺手映射盘符（需要凭据）
  powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 `
      -Movie2Root \\192.168.1.68\movie2 -MapShare -SmbUser tv -SmbPassword ***
#>
[CmdletBinding()]
param(
    [string] $Movie2Root = "Z:\movie2",
    [string] $OutSubDir  = "_dv",
    [int]    $Limit      = 3,
    [double] $ReserveGB  = 2.0,
    [switch] $AuditOnly,
    [switch] $DryRun,
    [switch] $Force,
    [switch] $MapShare,
    [string] $SmbUser = "",
    [string] $SmbPassword = "",
    [string] $RepoRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

function Info([string] $m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Ok([string] $m)   { Write-Host "  [ok] $m" -ForegroundColor Green }
function Warn([string] $m) { Write-Host "  [!!] $m" -ForegroundColor Yellow }

# ---------- 0. 仓库根 ----------
if (-not (Test-Path (Join-Path $RepoRoot "pyproject.toml"))) {
    throw "仓库根没找到 pyproject.toml：$RepoRoot（-RepoRoot 指定，或把仓库放到 C:\dvpack 这类短路径）"
}
$RepoRoot = (Resolve-Path $RepoRoot).Path

# ---------- 1. Python ----------
$Py = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command py -ErrorAction SilentlyContinue }
    if (-not $cmd) {
        throw "没找到 Python。先跑 scripts\deploy.ps1（会装 uv + 建 venv），或自己装 Python 3.11+ 并加进 PATH"
    }
    $Py = $cmd.Source
    Warn "没找到仓库内 .venv，用系统 Python：$Py"
}
else { Ok "Python：$Py" }

# ---------- 2. ffmpeg ----------
$ff = Join-Path $RepoRoot "tools\ffmpeg\bin\ffmpeg.exe"
if (Test-Path $ff) { Ok "ffmpeg：$ff" }
else {
    Warn "tools\ffmpeg\bin\ffmpeg.exe 不在，将回退 PATH 里的 ffmpeg（要求 PATH 里有 ffmpeg.exe）"
}

# ---------- 3. movie2 可达 ----------
if ($MapShare -and $Movie2Root -match "^\\\\") {
    # UNC 形式：映射一个盘符，媒体中心/工具都用盘符路径
    $share = $Movie2Root.TrimEnd("\")
    $drive = "Y:"
    Info "映射 $share → $drive"
    if ($SmbUser) {
        $cred = ConvertTo-SecureString $SmbPassword -AsPlainText -Force
        & net use $drive $share /user:$SmbUser $cred | Out-Null
    }
    else {
        & net use $drive $share | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { throw "net use 失败：$share（凭据不对或主机不通）" }
    $Movie2Root = $drive + "\"
    Ok "已映射：$Movie2Root"
}

if (-not (Test-Path $Movie2Root)) {
    throw "movie2 路径不存在：$Movie2Root（先 net use 映射，或用 -Movie2Root 指定盘符路径）"
}
Ok "片库：$Movie2Root"

$OutDir = Join-Path $Movie2Root $OutSubDir
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
Ok "产物目录：$OutDir（与原片同卷，空间预检读的就是这个卷的剩余量）"

# ---------- 4. 日志 ----------
$LogDir = Join-Path $RepoRoot "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"

# ---------- 5. 审计（只读） ----------
Info "审计片库（只读，不动文件）"
$AuditCsv = Join-Path $LogDir "native-audit-$Stamp.csv"
& $Py -m dvpack audit $Movie2Root -o $OutDir --csv $AuditCsv 2>&1 |
    Tee-Object -FilePath (Join-Path $LogDir "native-audit-$Stamp.log")
if ($LASTEXITCODE -ne 0) { Warn "audit 退出码 $LASTEXITCODE（可能有个别文件读不动，报告里有）" }
Ok "审计报告：$AuditCsv"

if ($AuditOnly) {
    Info "只审计模式，到此为止。"
    exit 0
}

# ---------- 6. 出片 ----------
Info "重封装（moov 前置，-c copy 不重编码；原片一律不动）"
$NativeArgs = @("-m", "dvpack", "native", $Movie2Root, "-o", $OutDir, "--limit", "$Limit", "--reserve", "$ReserveGB")
if ($DryRun)  { $NativeArgs += "--dry-run" }
if ($Force)   { $NativeArgs += "--force" }
& $Py @NativeArgs 2>&1 | Tee-Object -FilePath (Join-Path $LogDir "native-run-$Stamp.log")
$code = $LASTEXITCODE
if ($code -ne 0) { Warn "native 退出码 $code（空间不足会直接不开跑，见日志）" }

# ---------- 7. 交付说明 ----------
Info "电视端怎么验（断点继续播）"
Write-Host "  1. 媒体中心 → NAS 卡片（192.168.1.68/movie2）→ 进 $OutSubDir 目录"
Write-Host "  2. 播放一部：进度条能拖 = moov 前置生效（这正是断点续播的前提）"
Write-Host "  3. 看到一半退出 → 再从媒体中心进同一部 → 应提示「继续播放」"
Write-Host "  4. 书签键是绝对路径，所以产物一旦挪位置就续不上，别手动移动/改名"
Write-Host ""
Info "日志：$LogDir"
