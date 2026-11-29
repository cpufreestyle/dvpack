#!/usr/bin/env bash
# 电视原生媒体中心「浏览路径」的断点续播验收（真实用户路径，全程 adb 自动）。
#
# 路径：媒体中心 → 本地存储 → 视频 → multiscreen → long-front.mp4 → 播放
#       → **按 BACK 回到列表**（用户最自然的退出动作）→ 等电视写书签
#       → 再从列表进同一部 → 读起始位置。
#
# 与 verify-resume-tv.sh 的区别：
#   · verify-resume-tv.sh        用 intent 直拉本地文件（file://），全自动；
#   · 这个（--browse）            走媒体中心自己的浏览路径，测的是用户实际那条。
#
# 前提：测试片必须放在电视上媒体中心**认得的目录**里 ——
#   /storage/emulated/0/userdata/{Camera,multiscreen,screenshot}/   ← 实测只有这三个会被扫
#   （放 /sdcard/Movies 或 /storage/emulated/0/ 根下都看不见）
#
# 用法：
#   scripts/verify-resume-browse-tv.sh                       # 默认测 multiscreen/long-front.mp4
#   scripts/verify-resume-browse-tv.sh --file long-front.mp4 --play 80
set -uo pipefail

DEV="192.168.1.16:5555"
PKG="com.tcl.ui_mediaCenter"
FOLDER="multiscreen"
FILE="long-front.mp4"
PLAY=80
TOL=5
BACK_MODE="back"     # back=按 BACK 回列表（用户自然动作）；home=按 HOME 切后台

while [ $# -gt 0 ]; do
  case "$1" in
    --file)   FILE="$2"; shift 2 ;;
    --folder) FOLDER="$2"; shift 2 ;;
    --play)   PLAY="$2"; shift 2 ;;
    --tol)    TOL="$2"; shift 2 ;;
    --device) DEV="$2"; shift 2 ;;
    --home)   BACK_MODE="home"; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

adb -s "$DEV" get-state >/dev/null 2>&1 || { echo "电视不可达（adb $DEV）" >&2; exit 2; }

pos() {
  adb -s "$DEV" shell "dumpsys media_session" 2>&1 |
    grep -oE "position=[0-9]+" | head -1 | cut -d= -f2
}

dump_text() {
  adb -s "$DEV" shell "uiautomator dump /sdcard/_vb.xml >/dev/null 2>&1; cat /sdcard/_vb.xml" 2>&1 |
    tr '<' '\n<' | grep -oE 'text="[^"]+"' | sed 's/text="//; s/"$//'
}

# 从当前界面里找某个标题的坐标，取不到就返回空
find_bounds() {
  adb -s "$DEV" shell "uiautomator dump /sdcard/_vb.xml >/dev/null 2>&1; cat /sdcard/_vb.xml" 2>&1 |
    tr '<' '\n<' | grep -oE "text=\"$1\"[^>]*bounds=\"\\[[0-9]+,[0-9]+\\]\\[[0-9]+,[0-9]+\\]\"" |
    head -1 | grep -oE "\[[0-9]+,[0-9]+\]\[[0-9]+,[0-9]+\]" | head -1
}

tap_text() {
  # 点某个标题（取不到坐标就用 fallback）
  local label="$1" fb="$2" b x y
  b=$(find_bounds "$label")
  if [ -n "$b" ]; then
    x=$(echo "$b" | sed -E 's/\[([0-9]+),([0-9]+)\]\[([0-9]+),([0-9]+)\]/\1 \3/' | awk '{print int(($1+$2)/2)}')
    y=$(echo "$b" | sed -E 's/\[([0-9]+),([0-9]+)\]\[([0-9]+),([0-9]+)\]/\2 \4/' | awk '{print int(($1+$2)/2)}')
  else
    x=$(echo "$fb" | awk '{print $1}'); y=$(echo "$fb" | awk '{print $2}')
  fi
  echo "    点 '$label' @ ($x,$y)" >&2
  adb -s "$DEV" shell "input tap $x $y" >/dev/null 2>&1
}

open_in_media_center() {
  # 媒体中心 → 本地存储 → 视频 → 文件夹 → 文件
  adb -s "$DEV" shell "am force-stop $PKG" >/dev/null 2>&1; sleep 2
  adb -s "$DEV" shell "am start -n $PKG/.main.MainActivity" >/dev/null 2>&1
  sleep 7
  adb -s "$DEV" shell "input keyevent 22" >/dev/null 2>&1   # 焦点移到「本地存储」
  sleep 1.2
  adb -s "$DEV" shell "input keyevent 23" >/dev/null 2>&1   # 进入
  sleep 7
  adb -s "$DEV" shell "input tap 160 124" >/dev/null 2>&1   # 「视频」标签
  sleep 4
  adb -s "$DEV" shell "input tap 200 440" >/dev/null 2>&1   # 文件夹卡片
  sleep 4
}

echo "==> 打开：媒体中心 → 本地存储 → 视频 → $FOLDER → $FILE"
open_in_media_center
if ! dump_text | grep -q "$FILE"; then
  echo "文件列表里没有 '$FILE'。当前可见：$(dump_text | tr '\n' ' ')" >&2
  echo "  提醒：测试片必须在 /storage/emulated/0/userdata/{Camera,multiscreen,screenshot}/ 下" >&2
  exit 2
fi

# 点文件（long-front 在第一个格子；换文件名时用 uiautomator 取坐标）
adb -s "$DEV" shell "uiautomator dump /sdcard/_vb.xml >/dev/null 2>&1; cat /sdcard/_vb.xml" 2>&1 |
  tr '<' '\n<' | grep -oE "text=\"$FILE\"[^>]*bounds=\"\\[[0-9]+,[0-9]+\\]\\[[0-9]+,[0-9]+\\]\"" |
  head -1 | grep -oE "\[[0-9]+,[0-9]+\]\[[0-9]+,[0-9]+\]" | head -1 > /tmp/_vb_bounds 2>/dev/null
B=$(cat /tmp/_vb_bounds 2>/dev/null)
if [ -n "$B" ]; then
  X=$(echo "$B" | sed -E 's/\[([0-9]+),([0-9]+)\]\[([0-9]+),([0-9]+)\]/\1 \3/' | awk '{print int(($1+$2)/2)}')
  Y=$(echo "$B" | sed -E 's/\[([0-9]+),([0-9]+)\]\[([0-9]+),([0-9]+)\]/\2 \4/' | awk '{print int(($1+$2)/2)}')
else
  X=230; Y=440
fi
echo "==> 点文件坐标：($X,$Y)"
adb -s "$DEV" shell "input tap $X $Y" >/dev/null 2>&1
sleep 10
P_MID=$(pos); P_MID=${P_MID:-0}
if [ "$P_MID" -lt 1000 ]; then
  echo "播放没起来（10s 时 position=${P_MID}）" >&2
  exit 2
fi
echo "    起播 10s：position=${P_MID} ms"

sleep $((PLAY - 10))
P_EXIT=$(pos); P_EXIT=${P_EXIT:-0}
echo "    播 ${PLAY}s 后：position=${P_EXIT} ms"
if [ "$P_EXIT" -le "$P_MID" ]; then
  echo "播放中断或已播完（片长可能不足 ${PLAY}s），这个用例测不了续播" >&2
  exit 2
fi

if [ "$BACK_MODE" = "home" ]; then
  echo "==> 按 HOME 切后台（电视写书签的触发条件）"
  adb -s "$DEV" shell "input keyevent 3" >/dev/null 2>&1
  sleep 10
else
  echo "==> 按 BACK 回到列表（用户最自然的退出动作）"
  adb -s "$DEV" shell "input keyevent 4" >/dev/null 2>&1
  sleep 10
fi

echo "==> 再从列表进同一部"
adb -s "$DEV" shell "input tap $X $Y" >/dev/null 2>&1
sleep 6
P_START=$(pos); P_START=${P_START:-0}
echo "    重进 +6s：position=${P_START} ms"

EXPECT=$((P_EXIT + 6000))
DIFF=$((P_START - EXPECT)); [ "$DIFF" -lt 0 ] && DIFF=$((-DIFF))
echo
if [ "$P_START" -ge 5000 ] && [ "$DIFF" -le $((TOL * 1000)) ]; then
  echo "PASS：重进从 ~$((P_START / 1000))s 起播（期望 ~$((EXPECT / 1000))s）——断点续播成立"
  exit 0
fi
if [ "$P_START" -lt 5000 ]; then
  echo "FAIL：重进从 0 开始（${P_START} ms）——书签没生效"
  echo "  电视只在「切后台」时写书签；BACK 关闭播放器不写。用 --home 复测对照。"
else
  echo "FAIL：续上了但位置对不上（实际 ${P_START}ms / 期望 ${EXPECT}ms）"
fi
exit 1
