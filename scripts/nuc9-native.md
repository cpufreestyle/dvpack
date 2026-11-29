# 在 NUC9（片库主机）上出片

> ## ⚠️ 先看这条：独立产物目录在当前这台 NUC9 上放不下，实际要用「就地替换」
>
> 片库一共 **376.9GB**，NUC9 的 **D 盘只剩 57GB**；53 部待修片的独立产物要 **314GB**
> —— **`movie2/_dv/` 这种独立目录根本放不下**。
> 放得下的做法是**就地替换**：产物落临时目录 → 三道闸校验通过 → 原片改名 `.orig`
> → 产物改名回原路径 → 删 `.orig`。**文件名与路径完全不变** → 电视书签键（绝对路径）
> 继续有效，断点续播不受影响。
>
> 实际执行用：**`scripts/nuc9-fix-inplace.py`**（含内容等价校验 + 原子替换 + 异常回滚）。
> 本文档下方的 `nuc9-native.ps1` / `.sh` 是**独立产物目录**那条路的通用实现，
> 在片库盘更大、或只想先出几部试验片时用；**在当前这台 NUC9 上别用它跑全量**。

「电视原生播放器」链路的出片动作，可以整条搬到存放 `movie2` 的那台机器（NUC9，192.168.1.68）上做。

## 为什么值得搬

| | 现在（Mac 侧重封装） | 搬到 NUC9 |
|---|---|---|
| 磁盘 | Mac 只剩 ~29GB，单部 4K DV 5~26GB，**根本出不出一部完整片** | NUC9 D 盘只剩 57GB → **全量走就地替换**（峰值一部片） |
| 路径 | 出完还要拷回 NAS，路径可能漂 | 产物直接在片库里生成，**绝对路径天然稳定** |
| 书签 | 电视书签键是绝对路径，路径漂了就续不上 | 书签对得上，「断点继续播」成立 |
| 传输 | 每部几十 MB 跨网拷两遍 | 不拷 |

> 注：tv-opt 文档里已验收的落地形态是「**Mac 侧重封装 → NAS → 原生媒体中心播放**」。
> 搬到 NUC9 改的是**前半段（谁出片）**，后半段（NAS → 电视）不变。

## 产物必须落在 movie2 **内部**

两条硬约束：

1. 电视媒体中心只保存了 `192.168.1.68/movie2` 这一个 SMB 入口。产物放到别的共享/别的盘，**电视根本看不到**，书签也无从匹配。
2. 电视的书签键是文件的**绝对路径**（`toFileUri`）。产物落在片库里路径才稳定 —— 挪位置、改名，就等于换了书签名。

所以脚本默认把产物写在 `movie2/_dv/`（`_` 前缀的目录在扫描时会被跳过，不会被回头当成待修片重复处理）。

## 先确认 NUC9 是什么系统

两边记录打架，开机后一条命令就能定：

```bash
# 能 SSH 上 → Linux（samba 共享 + docker）
ssh root@192.168.1.68 'uname -a'
# 只有 SMB → Windows
```

- **Linux**：用 `scripts/nuc9-native.sh`；ffmpeg 用系统的（`apt install ffmpeg`）即可。
- **Windows**：用 `scripts/nuc9-native.ps1`；仓库里已自带 `tools/ffmpeg/bin/ffmpeg.exe`（PE32+ x86-64），不用另外装。

## 两个脚本

```bash
# Linux / macOS
scripts/nuc9-native.sh --movie2 /mnt/movie2 --audit-only    # 只审计，看谁要修、要腾多少 GB
scripts/nuc9-native.sh --movie2 /mnt/movie2 --limit 3         # 审计后出前 3 部
```

```powershell
# Windows
powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 -Movie2Root Z:\movie2 -AuditOnly
powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 -Movie2Root Z:\movie2 -Limit 3
# UNC 路径 + 顺手映射盘符
powershell -ExecutionPolicy Bypass -File scripts\nuc9-native.ps1 `
    -Movie2Root \\192.168.1.68\movie2 -MapShare -SmbUser tv -SmbPassword ***
```

两个脚本做的事一样：**审计（只读）→ 打印整批空间预算 → 按 `--limit` 出片 → 打印电视端验收步骤**。
出片参数 `-c copy`（不重编码）+ `-movflags +faststart`（moov 前置）—— 这是电视进度条能拖、断点续播能成立的前提。

## NUC9 开机后的核验清单

1. 系统类型：`uname -a`（Linux）还是 `systeminfo`（Windows）
2. `movie2` 的路径：Linux 挂载点 / Windows 盘符（`net use` 或资源管理器映射）
3. **产物卷剩余空间**：整批预算要求「待修片总大小 + 2GB」，脚本会自己算并拦下空间不足的批次
4. Python 3.11+（Windows 可跑 `scripts\deploy.ps1`，它会装 uv、建 venv、备好 ffmpeg.exe）
5. `tools/ffmpeg/bin/ffmpeg.exe`（Windows）或系统 ffmpeg（Linux）
6. 仓库放 `C:\dvpack` 这类**不带空格**的短路径（计划任务的 quoting 很脆）

## 电视端验收（出片后）

1. 媒体中心 → NAS 卡片（`192.168.1.68/movie2`）→ 进 `_dv` 目录
2. 播放一部：**进度条能拖** = moov 前置生效
3. **断点续播**：看到一半 → **按 HOME 回桌面**（不要按 BACK 关播放器！）→
   过一会儿再从媒体中心进同一部 → 应从上次位置继续
   - 电视**只在切后台时写书签**，BACK 关掉播放器不写 → 再进必然从头播
   - 书签按**绝对路径**记 → 产物别手动移动/改名
   - **看完即清书签** → 30 秒的短样本测不出续播，要用长片（>1 分钟）且别播到片尾
4. 要机器化验收（读电视的播放位置、给 PASS/FAIL）：
   `cpufreestyle/dvpack` 的 `scripts/verify-resume-tv.sh <电视上的文件> [--play 80]`
5. 就绪度判定（只读，不碰电视）：`python -m dvpack resume <产物或目录>`
