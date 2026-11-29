#!/usr/bin/env bash

# ⚠️ 空间现实（2026-11-29）：片库 376.9GB、NUC9 的 D 盘只剩 57GB，53 部待修片的独立
#    产物要 314GB —— **独立产物目录在当前这台 NUC9 上放不下**。
#    要跑全量请用 scripts/nuc9-fix-inplace.py（就地替换：路径不变 → 电视书签不断）。
#    本脚本是「独立产物目录」那条路的通用实现，适合片库盘更大或只出几部试验片。
# NUC9 出片脚本（Linux / macOS 版）。
#
# 在存放 movie2 的那台机器上跑「电视原生播放器」链路：审计 → 空间预检 → 出片。
# 产物落在 movie2 **内部**的子目录里，原因见 scripts/nuc9-native.md。
#
# 用法：
#   scripts/nuc9-native.sh --movie2 /mnt/movie2 --audit-only
#   scripts/nuc9-native.sh --movie2 /mnt/movie2 --limit 3
#
# 选项：
#   --movie2 <路径>     片库路径（必填）
#   --out-sub <名字>    产物子目录名，默认 _dv（在 movie2 内部）
#   --limit N           最多出 N 部，默认 3
#   --reserve GB        产物卷至少保留多少 GB，默认 2
#   --audit-only        只审计，不出片
#   --dry-run           只打印 ffmpeg 命令，不落盘
#   --force             产物已存在也重做
#   --repo-root <路径>  仓库根，默认脚本上级目录
set -euo pipefail

MOVIE2=""
OUT_SUB="_dv"
LIMIT=3
RESERVE=2
AUDIT_ONLY=0
DRY_RUN=0
FORCE=0
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --movie2)    MOVIE2="$2"; shift 2 ;;
    --out-sub)   OUT_SUB="$2"; shift 2 ;;
    --limit)     LIMIT="$2"; shift 2 ;;
    --reserve)   RESERVE="$2"; shift 2 ;;
    --audit-only) AUDIT_ONLY=1; shift ;;
    --dry-run)   DRY_RUN=1; shift ;;
    --force)     FORCE=1; shift ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    -h|--help)   sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

[ -n "$MOVIE2" ] || { echo "必须给 --movie2 <片库路径>" >&2; exit 2; }
[ -f "$REPO_ROOT/pyproject.toml" ] || { echo "仓库根不对：$REPO_ROOT" >&2; exit 2; }
[ -d "$MOVIE2" ] || { echo "片库路径不存在：$MOVIE2（先 mount 或 net use 映射）" >&2; exit 2; }

# ---- Python ----
if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
  PY="$REPO_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "没找到 python3" >&2; exit 1
fi
echo "==> Python：$PY"

# ---- ffmpeg ----
FF="$REPO_ROOT/tools/ffmpeg/bin/ffmpeg"
[ -x "$FF" ] || { FF="$(command -v ffmpeg || true)"; }
[ -n "$FF" ] && [ -x "$FF" ] || { echo "找不到 ffmpeg：仓库 tools/ffmpeg/bin 下没有，PATH 里也没有" >&2; exit 1; }
echo "==> ffmpeg：$FF"

OUT_DIR="$MOVIE2/$OUT_SUB"
mkdir -p "$OUT_DIR"
echo "==> 片库：$MOVIE2"
echo "==> 产物目录：$OUT_DIR（与原片同卷，空间预检读的就是这个卷的剩余量）"

LOG_DIR="$REPO_ROOT/logs"
mkdir -p "$LOG_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "==> 审计片库（只读，不动文件）"
set +e
"$PY" -m dvpack audit "$MOVIE2" -o "$OUT_DIR" --csv "$LOG_DIR/native-audit-$STAMP.csv" 2>&1 | tee "$LOG_DIR/native-audit-$STAMP.log"
set -e
echo "  [ok] 审计报告：$LOG_DIR/native-audit-$STAMP.csv"

if [ "$AUDIT_ONLY" = "1" ]; then
  echo "==> 只审计模式，到此为止。"
  exit 0
fi

echo "==> 重封装（moov 前置，-c copy 不重编码；原片一律不动）"
set +e
"$PY" -m dvpack native "$MOVIE2" -o "$OUT_DIR" --limit "$LIMIT" --reserve "$RESERVE" \
  $([ "$DRY_RUN" = "1" ] && echo --dry-run) \
  $([ "$FORCE" = "1" ] && echo --force) 2>&1 | tee "$LOG_DIR/native-run-$STAMP.log"
set -e

cat <<EOF

==> 电视端怎么验（断点继续播）
  1. 媒体中心 → NAS 卡片（192.168.1.68/movie2）→ 进 $OUT_SUB 目录
  2. 播放一部：进度条能拖 = moov 前置生效（这正是断点续播的前提）
  3. 看到一半退出 → 再从媒体中心进同一部 → 应提示「继续播放」
  4. 书签键是绝对路径，产物一旦挪位置就续不上，别手动移动/改名
EOF
