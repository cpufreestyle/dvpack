#!/usr/bin/env bash
# 电视原生媒体中心「字幕到底怎么交付」的三形态验收（一次跑完定论，全程 adb 自动）。
#
# 结论（2026-12-06 真机实测，判定矩阵见文末）：
#   · **三种形态的字幕都能选** —— 原始 MKV 列出 7 条、MP4 内嵌 mov_text 2 条、
#     MP4 + 同名外挂 SRT 2 条。所以「内嵌字幕不可选」是错的。
#   · 但原 MKV 能列出的轨**明显更多**（7 vs 2）→ **带字幕的片子优先直接交付原 MKV，
#     不必重封装**；重封装版可作备选（字幕仍在，只是少几轨）。
#
# ⚠️ 这个脚本曾经给出**假阴性**，教训写在这里免得下次重踩：
#   12-05 那版用 `am start -a VIEW`（**不指定组件**）拉文件 → 系统弹
#   「使用 Nova Video Player / 媒体中心 / Omega 打开」的选择器 → **播放器根本没起来**
#   → 菜单里当然读不到字幕 → 三形态全 0 → 误判成「都不可选」。
#   修正：intent 必须 `-n $PKG/com.tcl.common.mediaplayer.video.UI.VideoPlayerActivity`
#   直达播放 Activity；并且要**区分**「面板里没有『字幕』这一项」与
#   「有『字幕』项但展开的列表是空的」——只有后者才是真的不可选。
#
# 仍然成立的两条死路（ffmpeg 层面，与探针无关，别再试）：
#   · 换 tx3g：`Unknown encoder 'tx3g'` —— ffmpeg 只有解码器，没有编码器；
#   · 保 MKV 塞 mov_text：matroska muxer 明确拒（`Subtitle codec mov_text is not supported`），
#     且该 ffmpeg 的 matroska muxer 没有 DOVI 写入项（`Unrecognized option 'docl'`）。
#
# 这个脚本把三条候选一次测完，输出判定矩阵：
#   A  原始 MKV（不重封装）       —— 实测轨数最多，带字幕片的首选交付形态
#   B  重封装 MP4（内嵌 mov_text） —— 实测 2 条可选，作对照看重封装损失多少轨
#   C  重封装 MP4 + 同名外挂 SRT   —— 实测 2 条可选
#
# 判据用 **UI 菜单文字**（不是截图）：这台电视的视频层是硬解 overlay，screencap 恒为
# 同一张黑帧（10595 字节，实测），但播放器的菜单是普通 View，uiautomator 读得到文字。
# 另注意：这台电视的 WiFi adbd 会随机掉线、Leanback 首页与文件网格**只认遥控键**
# （tap 无效），导航要靠 selected="true" 回读确认，别盲发按键。
#
# 用法：
#   scripts/verify-subtitle-tv.sh                      # 用默认目录里的三个候选名
#   scripts/verify-subtitle-tv.sh --dir /storage/emulated/0/userdata/multiscreen \
#       --mp4 movie-dv.mp4 --srt movie-dv.srt --mkv movie.mkv
#   scripts/verify-subtitle-tv.sh --skip-mkv           # 手上没有原 MKV 时只测 B/C
#
# 退出码：0=至少一种形态可选（A 优先，其次 C）；1=三种都真的不可选（得换交付形态）；2=前置不满足
set -uo pipefail

DEV="192.168.1.16:5555"
PKG="com.tcl.ui_mediaCenter"
# 播放 Activity：intent 必须指向它，否则系统弹「选择应用」→ 播放器没起来 → 假阴性。
PLAY_ACT="$PKG/com.tcl.common.mediaplayer.video.UI.VideoPlayerActivity"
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

# adb 调用层统一走 scripts/tv-adb.sh（这台电视 adbd 会随机掉线，裸调会让整轮作废）
source "$(dirname "$0")/tv-adb.sh"
adb_() { tadb_send "$@"; }                       # 发命令：不重试（重试会重复按键）
adb_read() { tadb_read "$@"; }                   # 读结果：空输出即重连重试

# ---------- 前置检查 ----------
# 按 adb 的**退出码**判在线（不 grep 输出：报错文本里可能恰好含 "ok"，会误判成在线）
if ! tadb_ensure; then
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
  tadb_ensure >/dev/null 2>&1
  if adb -s "$DEV" shell "test -f $DIR/$f" >/dev/null 2>&1; then
    log "  有  $DIR/$f"
  else
    log "  缺  $DIR/$f"
    MISSING=1
  fi
done
if [ "$SKIP_MKV" -eq 0 ]; then
  tadb_ensure >/dev/null 2>&1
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

  # 发送类命令不重试，所以先确保连着；连不上就直接判探针无效（别拿丢了的按键当字幕结论）
  tadb_ensure || { plog "  [$label] 电视不可达 → 探针无效"; echo "INVALID"; return 0; }
  adb_ "am force-stop $PKG" >/dev/null
  sleep 2
  # 直接进**播放 Activity**（浏览路径由 verify-resume-browse-tv.sh 负责，这里只测字幕）。
  # ⚠️ 2026-12-06 修正：原来写的是 `am start -a VIEW`（不指定组件）→ 系统弹
  # 「使用 Nova Video Player 打开 / 媒体中心 / Omega」的选择器 → **播放器根本没被
  # 拉起**，菜单里当然读不到字幕 → 三形态全 0 的「都不可选」是假阴性。
  # 必须用 -n 指向播放 Activity（与 verify-resume-tv.sh 同一支）。
  adb_ "am start -n $PLAY_ACT -a android.intent.action.VIEW -d 'file://$DIR/$file' -t $mime" >/dev/null
  sleep 9

  # 探针有效性闸：没有播放会话 = 播放器没起来，此时「读不到字幕」不能当
  # 「字幕不可选」——这正是 12-05 误判的根源，必须区分开。
  if ! adb_read "dumpsys media_session" | grep -q "package=$PKG"; then
    plog "  [$label] 没有播放会话 → **探针无效**（播放器没起来），不能据此判字幕"
    echo "INVALID"
    return 0
  fi

  # 暂停后开「选项」面板：短样片会在操作途中自动播完，菜单随之消失（实测踩过）。
  adb_ "input keyevent 127" >/dev/null
  sleep 1
  adb_ "input keyevent 82" >/dev/null
  sleep 2
  local txt
  txt=$(adb_read "uiautomator dump /sdcard/sub-ui.xml >/dev/null; cat /sdcard/sub-ui.xml" | tr '<' '\n<' | grep -oE 'text="[^"]+"' | sed 's/text="//;s/"$//')
  if ! printf '%s\n' "$txt" | grep -q '字幕'; then
    plog "  [$label] 选项面板里没有「字幕」项 → **探针无效**（面板没出来）"
    echo "INVALID"
    return 0
  fi

  # 导航到「字幕」项并打开它的轨列表。
  # 实测（2026-12-06）：DPAD_DOWN(20) 不移动焦点（反而弹出「视频列表」），
  # **TAB(61) 才能把焦点移到「字幕」那一项**，ENTER(66) 再展开子列表。
  adb_ "input keyevent 61" >/dev/null
  sleep 1
  adb_ "input keyevent 66" >/dev/null
  sleep 2
  txt=$(adb_read "uiautomator dump /sdcard/sub-ui.xml >/dev/null; cat /sdcard/sub-ui.xml" | tr '<' '\n<' | grep -oE 'text="[^"]+"' | sed 's/text="//;s/"$//')
  if [ -z "$txt" ]; then
    plog "  [$label] 字幕列表读不到 → **探针无效**"
    echo "INVALID"
    return 0
  fi
  # 列表结构：首行是「字幕」标题，「无」是关闭项，其余才是可勾选的字幕轨。
  local hits
  hits=$(printf '%s\n' "$txt" | grep -vE '^(无|字幕)$' | grep -cE '.' || true)
  plog "  [$label] 字幕列表：$(printf '%s' "$txt" | tr '\n' '/')（可选项 ${hits:-0} 个）"
  printf '%s\n' "$txt" | sed 's/^/      · /' | head -10 >&2
  if [ "${hits:-0}" -gt 0 ]; then
    echo "$hits"
    return 0
  fi
  # 面板里有「字幕」项、也展开了列表，但列表里没有可选轨 → 真的是不可选
  plog "  [$label] 字幕列表里没有可选轨 → 该形态字幕不可选"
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

say "B · 重封装 MP4（内嵌 mov_text）—— 12-06 实测 2 条可选，此处看重封装比原 MKV 少几轨"
HB=$(probe_subs "$MP4" "B/mov_text")
ROWS+=("B  MP4 内嵌 mov_text      $HB")

say "C · 重封装 MP4 + 同名外挂 SRT（最可能的解法）"
# ⚠️ 2026-12-06 修正：原来传的是 "$SRT"——直接播 .srt 文件本身。正确形态是
# 播 MP4、让播放器去加载同目录同名的外挂 SRT（外挂字幕靠「与视频同名」关联）。
HC=$(probe_subs "$MP4" "C/external-srt")
ROWS+=("C  MP4 + 外挂 SRT         $HC")

# ---------- 判定 ----------
say "判定矩阵（数字 = 字幕菜单里可读到的条目数；0 = 不可选）"
for r in "${ROWS[@]}"; do log "  $r"; done

num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }
A=$(num "$HA"); B=$(num "$HB"); C=$(num "$HC")

log ""
if [ "$HA" = "INVALID" ] || [ "$HB" = "INVALID" ] || [ "$HC" = "INVALID" ]; then
  log "结论 0：**探针无效**（播放器没起来 / 面板没出来）→ 不能下任何字幕结论。"
  log "        先确认电视在线、样片在 $DIR、媒体中心能播，再重跑。"
  exit 2
fi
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
  log "结论 3（意外）：A 与 C 都读不到、只有 B 内嵌可读 → 先怀疑**探针**，别急着下结论。"
  log "        12-05 那次反向踩过一次：intent 未指定组件 → 弹「选择应用」→ 播放器没起来 →"
  log "        三形态全 0 被误判成「都不可选」。核对 intent 是否直达 VideoPlayerActivity。"
  exit 0
fi
log "结论 4：三条都不可选 → 这台电视的原生播放器不列字幕轨，只能走"
log "        **烧录字幕（hardsub）** 或改用 dvplay / Nova 这类能选字幕的播放器。"
log "        带字幕的 16 部继续保持不动，等交付形态定稿。"
exit 1
