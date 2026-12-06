#!/usr/bin/env bash
# 电视原生播放器的「断点续播」真机验收（只读，不动电视上的文件）。
#
# 协议（2026-11-29 在 MAGE20-A1 / com.tcl.ui_mediaCenter 上实测确定）：
#   播放 → **HOME 切后台** → 等电视写书签 → 彻底杀掉应用进程 → 用同一 URI 重进
#   → 读 media_session 的起始位置。
#
# 为什么必须是 HOME 而不是 BACK：
#   电视只在**切后台**时写书签；BACK 把播放器关掉时不写（实测 4 次一致），
#   于是「退出再进从头播」，看起来就是断点续播没生效。
#
# 为什么要在重进前杀进程：
#   不杀的话播放器可能还活着，量到的是"会话没结束"，不是"书签生效"。
#
# 用法：
#   scripts/verify-resume-tv.sh /sdcard/Movies/xxx.mp4
#   scripts/verify-resume-tv.sh /sdcard/Movies/xxx.mp4 --play 80 --device 192.168.1.16:5555
#   scripts/verify-resume-tv.sh --manual        # 人工驱动：走媒体中心浏览 NAS 的真实路径
#
# 退出码：0=PASS，1=FAIL，2=用法/环境错误/用例无效。
set -uo pipefail

DEV="192.168.1.16:5555"
# 电视 adbd 会随机掉线（2026-12-06 单会话 7 次）→ 统一走带重连的调用层
source "$(dirname "$0")/tv-adb.sh"
FILE=""
PLAY=80
TOL=5
MANUAL=0
WATCH=300

while [ $# -gt 0 ]; do
  case "$1" in
    --play)   PLAY="$2"; shift 2 ;;
    --device) DEV="$2"; shift 2 ;;
    --tol)    TOL="$2"; shift 2 ;;
    --manual) MANUAL=1; shift ;;
    --watch)  WATCH="$2"; shift 2 ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) FILE="$1"; shift ;;
  esac
done

PKG="com.tcl.ui_mediaCenter"
ACT="$PKG/com.tcl.common.mediaplayer.video.UI.VideoPlayerActivity"

pos() {
  tadb_read "dumpsys media_session" |
    grep -oE "position=[0-9]+" | head -1 | cut -d= -f2
}

# ---------------------------------------------------------------- 人工驱动模式
if [ "$MANUAL" = "1" ]; then
  tadb_ensure || { echo "电视不可达（adb $DEV）" >&2; exit 2; }
  echo "==> 人工驱动模式：走媒体中心浏览 NAS 的真实路径"
  echo "    脚本每 0.5s 读一次播放位置，全程 ${WATCH}s"
  echo
  echo "  第 1 步：在媒体中心里播放 NAS 上的那部片子，让它播起来（>5s）"
  echo "  第 2 步：脚本看到播放开始后，会提示你 —— 那时按 **HOME 回桌面**（不是 BACK），等 10 秒"
  echo "  第 3 步：再从媒体中心重新进同一部，脚本自动比对起始位置"
  echo
  PLATEAU=0
  START=0
  SEEN=0
  END=$(( $(date +%s) + WATCH ))
  while [ "$(date +%s)" -lt "$END" ]; do
    P=$(pos)
    P=${P:-0}
    if [ "$PLATEAU" -eq 0 ]; then
      # 还没进入播放平台：等一个 >5s 的值
      if [ "$P" -gt 5000 ]; then PLATEAU=$P; SEEN=1; echo "  [检测到播放] 位置 ${PLATEAU} ms —— 现在按 HOME 回桌面，等 10 秒再重新进同一部"; fi
    elif [ "$START" -eq 0 ]; then
      # 平台期：位置掉下来（< 一半）就是重新进入，取掉下来那一下的值
      if [ "$P" -lt $((PLATEAU / 2)) ]; then
        START=$P
        echo "  [检测到重新进入] 起始位置 ${START} ms"
        # 再观察 6s 确认它在推进（排除读到的是陈旧快照）
        sleep 6
        P2=$(pos); P2=${P2:-0}
        if [ "$P2" -le "$START" ]; then
          echo "  [注意] 重进后位置没有推进（${START} → ${P2}），读到的是陈旧快照"
        else
          echo "  [确认] 重进后位置在推进（${START} → ${P2} ms）"
        fi
      fi
    fi
    sleep 0.5
  done
  echo
  if [ "$PLATEAU" -eq 0 ]; then
    echo "用例无效：全程没检测到播放（>5s）。确认片子真的播起来了。" >&2
    exit 2
  fi
  if [ "$START" -eq 0 ]; then
    echo "用例无效：没检测到重新进入。确认你确实退出了播放器又重新进了同一部。" >&2
    exit 2
  fi
  echo "退出时位置 ≈ ${PLATEAU} ms，重新进入起始位置 = ${START} ms"
  if [ "$START" -ge 5000 ] && [ "$START" -ge $((PLATEAU / 2)) ]; then
    echo "PASS：重新进入不是从 0 开始，而是接着上次的位置 —— 断点续播成立"
    exit 0
  fi
  echo "FAIL：重新进入几乎从 0 开始（${START} ms）—— 书签没生效"
  echo "  排查：① 退出方式是不是 HOME（BACK 不写书签）② 片子是不是在电视浏览得到的共享里"
  echo "        ③ 是不是被'看完了'清掉了书签（别播到片尾）"
  exit 1
fi

[ -n "$FILE" ] || { echo "用法：$0 <电视上的文件路径> [--play 秒] [--device host:port] | --manual" >&2; exit 2; }

tadb_ensure || { echo "电视不可达（adb $DEV）" >&2; exit 2; }
tadb_ensure >/dev/null 2>&1
adb -s "$DEV" shell "test -f '$FILE'" >/dev/null 2>&1 || { echo "电视上找不到：$FILE" >&2; exit 2; }

play() {
  adb -s "$DEV" shell "am start -n $ACT -a android.intent.action.VIEW -d 'file://$FILE' -t video/mp4" >/dev/null 2>&1
}

echo "==> 电视 $DEV · 文件 $FILE"
echo "==> 播放 ${PLAY}s"
adb -s "$DEV" shell "am force-stop $PKG" >/dev/null 2>&1; sleep 2
play
sleep 10
P_MID=$(pos)
if [ -z "$P_MID" ] || [ "$P_MID" -lt 1000 ]; then
  echo "用例无效：播放没起来（10s 时位置=${P_MID:-?}）" >&2
  echo "  查：文件能不能被解码、媒体中心是不是被别的窗口挡住了" >&2
  exit 2
fi
echo "    起播 10s 位置：${P_MID} ms"
sleep $((PLAY - 10))
P_EXIT=$(pos)
echo "    退出时位置：${P_EXIT:-?} ms"
if [ -z "$P_EXIT" ] || [ "$P_EXIT" -le "$P_MID" ]; then
  echo "用例无效：播放中断或已播完（片长可能小于 ${PLAY}s）。" >&2
  echo "  电视把看完的片子当'已看完'并清掉书签——这种片子测不出续播，用长片测。" >&2
  exit 2
fi

echo "==> HOME 切后台（电视写书签的触发条件），等 8s"
adb -s "$DEV" shell "input keyevent 3" >/dev/null 2>&1
sleep 8

echo "==> 杀掉应用进程（排除'会话没结束'的假象）"
adb -s "$DEV" shell "am force-stop $PKG" >/dev/null 2>&1
sleep 3

echo "==> 用同一 URI 重进"
play
sleep 6
P_START=$(pos)
echo "    重进后位置：${P_START:-?} ms"

P_START=${P_START:-0}
EXPECT=$((P_EXIT + 6000))
DIFF=$((P_START - EXPECT))
[ "$DIFF" -lt 0 ] && DIFF=$((-DIFF))

echo
if [ "$DIFF" -le $((TOL * 1000)) ]; then
  echo "PASS：重进从 ~$((P_START / 1000))s 起播（期望 ~$((EXPECT / 1000))s）——断点续播成立"
  exit 0
fi

echo "FAIL：重进从 ~$((P_START / 1000))s 起播，期望 ~$((EXPECT / 1000))s"
if [ "$P_START" -lt 5000 ]; then
  echo "  诊断：几乎从头播 → 电视没写书签。"
  echo "        本脚本已用 HOME 触发；仍失败多半是：文件不在电视浏览得到的共享里、"
  echo "        片长太短、或电视侧书签被'看完了'清掉。"
else
  echo "  诊断：续上了但位置对不上 → 检查电视是否在同一次播放里改写了书签位置。"
fi
exit 1
