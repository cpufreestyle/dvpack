#!/usr/bin/env bash
# 电视原生媒体中心「字幕到底怎么交付」的三形态验收（一次跑完定论，全程 adb 自动）。
#
# 背景（都有实测依据，别再猜）：
#   · dvpack native 把源字幕转成 MP4 的 mov_text（native.py:364 `-c:s mov_text`），
#     代码注释自己标着「电视读 mov_text 未实测」→ 2026-12-05 实测结论：**内嵌字幕不可选**。
#   · 换 tx3g 这条退路**不存在**：ffmpeg 没有 tx3g 编码器（实测 `Unknown encoder 'tx3g'`）。
#   · 保 MKV 再塞 mov_text 也不行：matroska muxer 明确拒（`Subtitle codec mov_text is not supported`），
#     且该 ffmpeg 的 matroska muxer 没有 DOVI 写入选项（`Unrecognized option 'docl'`）。
#   → 只剩两条活路：**同名外挂 SRT**，或**直接播原始 MKV**（发行组的原片本就带 DV + subrip/ass）。
#
# 这个脚本把三条候选一次测完，输出判定矩阵，直接告诉你该走哪条：
#   A  原始 MKV（不重封装）      —— 若字幕可选且 DV 徽标亮 → 带字幕的片子根本不用动
#   B  重封装 MP4（内嵌 mov_text）—— 已知不可选，留作对照，确认不是偶发
#   C  重封装 MP4 + 同名外挂 SRT  —— 最可能的解法
#
# 判据用 **UI 菜单文字**（不是截图）：这台电视的视频层是硬解 overlay，screencap 恒为
# 同一张黑帧（10595 字节，实测），但播放器的菜单是普通 View，uiautomator 读得到文字
# （首页「本地存储」「添加NAS设备」「无视频」都是这么读到的）。
#
# 用法：
#   scripts/verify-subtitle-tv.sh                      # 用默认目录里的三个候选名
#   scripts/verify-subtitle-tv.sh --dir /storage/emulated/0/userdata/multiscreen \
#       --mp4 movie-dv.mp4 --srt movie-dv.srt --mkv movie.mkv
#   scripts/verify-subtitle-tv.sh --skip-mkv           # 手上没有原 MKV 时只测 B/C
#
# 退出码：0=C 通过（外挂 SRT 可行）；1=三条全不可选（得换交付形态）；2=前置不满足
set -uo pipefail

DEV="192.168.1.16:5555"
PKG="com.tcl.ui_mediaCenter"
DIR="/storage/emulated/0/userdata/multiscreen"
MP4=""
SRT=""
MKV=""
SKIP_MKV=0
MENU_KEYS="82 21 20"      # MENU / DPAD_DOWN / DPAD_UP，逐个试到菜单出来为止

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)      DIR="$2"; shift 2 ;;
    --mp4)      MP4="$2"; shift 2 ;;
    --srt)      SRT="$2"; shift 2 ;;
    --mkv)      MKV="$2"; shift 2 ;;
    --skip-mkv) SKIP_MKV=1; shift ;;
    --dev)      DEV="$2"; shift 2 ;;
    -h|--help)  sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

log() { printf '%s\n' "$*"; }
# probe_subs 用命令替换取返回值 → 它内部的日志**必须走 stderr**，否则会被当成数字捕获
plog() { printf '%s\n' "$*" >&2; }
say() { printf '\n=== %s\n' "$*"; }

adb_() { adb -s "$DEV" shell "$@" 2>&1; }

# ---------- 前置检查 ----------
# 按 adb 的**退出码**判在线（不 grep 输出：报错文本里可能恰好含 "ok"，会误判成在线）
if ! adb -s "$DEV" shell true >/dev/null 2>&1; then
  log "FAIL  电视不在线（$DEV）。先确认已开机且 adb 可达：adb connect $DEV"
  log "      当前 adb devices：$(adb devices | awk 'NR>1 && $2=="device"{printf "%s ", $1}')"
  exit 2
fi

# 外挂 SRT 默认与 MP4 同名换后缀
[ -n "$MP4" ] && [ -z "$SRT" ] && SRT="${MP4%.*}.srt"

say "前置：目录与文件"
MISSING=0
for f in "$MP4" "$SRT"; do
  [ -z "$f" ] && continue
  if adb -s "$DEV" shell "test -f $DIR/$f" >/dev/null 2>&1; then
    log "  有  $DIR/$f"
  else
    log "  缺  $DIR/$f"
    MISSING=1
  fi
done
if [ "$SKIP_MKV" -eq 0 ]; then
  if [ -n "$MKV" ] && adb -s "$DEV" shell "test -f $DIR/$MKV" >/dev/null 2>&1; then
    log "  有  $DIR/$MKV"
  else
    log "  无  原 MKV（${MKV:-未指定}）→ 跳过 A 形态，只测 B/C"
    SKIP_MKV=1
  fi
fi
[ "$MISSING" -eq 1 ] && { log "FAIL  候选文件不齐，先把样本放进 $DIR（媒体中心只扫这个目录）"; exit 2; }

# ---------- 单形态测试：起播 → 唤菜单 → 读字幕项 ----------
# 输出：找到的字幕相关条目数（stdout 最后一行是数字）
probe_subs() {
  local file="$1" label="$2"
  local ext="${file##*.}" mime="video/mp4"
  [ "$ext" = "mkv" ] && mime="video/x-matroska"

  adb_ "am force-stop $PKG" >/dev/null
  sleep 2
  adb_ "am start -n $PKG/.main.MainActivity" >/dev/null
  sleep 6

  # 直接 intent 拉起（浏览路径由 verify-resume-browse-tv.sh 负责，这里只测字幕）
  adb_ "am start -a android.intent.action.VIEW -d 'file://$DIR/$file' -t $mime" >/dev/null
  sleep 9

  for k in $MENU_KEYS; do
    adb_ "input keyevent $k" >/dev/null
    sleep 2
    adb_ "uiautomator dump /sdcard/sub-ui.xml" >/dev/null
    local txt
    txt=$(adb_ "cat /sdcard/sub-ui.xml" | tr '<' '\n<' | grep -oE 'text="[^"]+"' | sed 's/text="//;s/"$//')
    # 命中「字幕 / Subtitle / 中文 / 英语 / 关闭 / off」即认为菜单里有字幕项
    local hits
    hits=$(printf '%s\n' "$txt" | grep -icE '字幕|subtitle|track|中文|简体|繁体|英语|english|日文|关闭|off' || true)
    if [ "${hits:-0}" -gt 0 ]; then
      plog "  [$label] 菜单命中 $hits 条字幕相关项（按键 $k 唤出）"
      printf '%s\n' "$txt" | grep -iE '字幕|subtitle|中文|英语|english|关闭|off' | sed 's/^/      · /' | head -8 >&2
      echo "$hits"
      return 0
    fi
  done
  # 菜单出来了但没字幕项 → 说明播放器压根不列字幕轨
  adb_ "uiautomator dump /sdcard/sub-ui.xml" >/dev/null
  local any
  any=$(adb_ "cat /sdcard/sub-ui.xml" | grep -c 'text=' || true)
  plog "  [$label] 菜单可读（$any 个文字节点）但**无字幕项** → 该形态字幕不可选"
  echo "0"
  return 0
}

# ---------- 跑三形态 ----------
declare -a ROWS=()

if [ "$SKIP_MKV" -eq 0 ]; then
  say "A · 原始 MKV（不重封装，DV 靠 EBML 里的 DOVI 配置）"
  HA=$(probe_subs "$MKV" "A/mkv")
  ROWS+=("A  原始 MKV              $HA")
else
  HA="-"; ROWS+=("A  原始 MKV              （跳过）")
fi

say "B · 重封装 MP4（内嵌 mov_text）—— 已知 12-05 不可选，此处作对照"
HB=$(probe_subs "$MP4" "B/mov_text")
ROWS+=("B  MP4 内嵌 mov_text      $HB")

say "C · 重封装 MP4 + 同名外挂 SRT（最可能的解法）"
HC=$(probe_subs "$SRT" "C/external-srt")
ROWS+=("C  MP4 + 外挂 SRT         $HC")

# ---------- 判定 ----------
say "判定矩阵（数字 = 字幕菜单里可读到的条目数；0 = 不可选）"
for r in "${ROWS[@]}"; do log "  $r"; done

num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }
A=$(num "$HA"); B=$(num "$HB"); C=$(num "$HC")

log ""
if [ "$A" -gt 0 ]; then
  log "结论 1：**原始 MKV 就能选字幕** → 带字幕的片子不该重封装，直接交付原 MKV。"
  log "        （dvpack native 对这批片应判 skip/keep-mkv，别就地替换）"
  exit 0
fi
if [ "$C" -gt 0 ]; then
  log "结论 2：**只有同名外挂 SRT 能用** → 交付形态改成 MP4 + 同名 .srt 成对落盘。"
  log "        建议给 dvpack native 加 --with-srt：重封装时把源字幕轨一并导出成同名 .srt。"
  exit 0
fi
if [ "$B" -gt 0 ]; then
  log "结论 3（意外）：内嵌 mov_text 其实可选 → 12-05 那次是偶发，复核影片与入口。"
  exit 0
fi
log "结论 4：三条都不可选 → 这台电视的原生播放器不列字幕轨，只能走"
log "        **烧录字幕（hardsub）** 或改用 dvplay / Nova 这类能选字幕的播放器。"
log "        带字幕的 16 部继续保持不动，等交付形态定稿。"
exit 1
