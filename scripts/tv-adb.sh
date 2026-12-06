#!/usr/bin/env bash
# 电视 adb 的共享调用层 —— 三个 verify-*.sh 共用（此前各自裸调 adb，掉线即整轮作废）。
#
# 为什么需要：这台 TCL（192.168.1.16:5555，tcl_m7642）的 WiFi adbd **会在命令之间随机掉线**
# （2026-12-06 一个会话内掉线 7 次），表现有三种：
#   · `adb devices` 里变 offline 或直接消失；
#   · `input keyevent` 发出去不生效（焦点不动）；
#   · `uiautomator dump` 返回 0 字节文件。
# 一旦中途掉线，前面所有的导航与起播都白做，整轮验收作废。
#
# 分工（关键）：
#   tadb_send  发命令用，**不重试** —— `input keyevent` / `am start` 这类本来就无输出，
#              按"空输出即失败"去重试会重复按键，把导航搞乱。
#   tadb_read  读结果用，**空输出即重连重试** —— dump / cat / dumpsys 这类返回空
#              几乎只可能是掉线或 dump 文件没写成。
#   tadb_ok    探测设备是否可达（按退出码，不看输出文本）。
#
# 另两条已实测的设备脾气（写在这里免得下一个人重新踩）：
#   · 首页 Leanback 卡片行与文件网格**只认遥控键，input tap 无效**；
#   · 视频层是硬解 overlay，`screencap` 恒为同一张 10595 字节黑帧 → 取证只能读 UI 文字。

# 调用方需先定义 DEV（默认给这台电视）
: "${DEV:=192.168.1.16:5555}"

TADB_DEAD="${TADB_DEAD:-}"      # 一旦确认不可达就短路（调用方常开 set -u，必须显式初始化）
TADB_TRIES="${TADB_TRIES:-4}"
TADB_SLEEP="${TADB_SLEEP:-2}"

# 设备可达性：按 adb shell 的**退出码**判（不 grep 输出，报错文本可能含关键字）
tadb_ok() { adb -s "$DEV" shell true >/dev/null 2>&1; }

# 掉线就重连。返回 0=已可达
tadb_ensure() {
  local i
  [ -n "$TADB_DEAD" ] && return 1
  for i in $(seq 1 "$TADB_TRIES"); do
    tadb_ok && return 0
    adb disconnect "$DEV" >/dev/null 2>&1
    sleep 1
    adb connect "$DEV" >/dev/null 2>&1
    sleep "$TADB_SLEEP"
  done
  return 1
}
export TADB_DEAD

# 发命令（不重试）：按键、启动 Activity 等
tadb_send() { adb -s "$DEV" shell "$@" 2>&1; }

# 读结果（空输出即重连重试）：dump / cat / dumpsys
# 用法：out=$(tadb_read "uiautomator dump /sdcard/u.xml >/dev/null; cat /sdcard/u.xml")
#
# 一旦确认不可达就置 TADB_DEAD 并**短路**：否则每个读点都各自重连几轮，
# 设备真死时脚本要卡好几分钟才能报出失败（实测踩过）。
tadb_read() {
  local i out
  [ -n "$TADB_DEAD" ] && return 1
  for i in $(seq 1 "$TADB_TRIES"); do
    out=$(adb -s "$DEV" shell "$@" 2>/dev/null)
    [ -n "$out" ] && { printf '%s\n' "$out"; return 0; }
    adb disconnect "$DEV" >/dev/null 2>&1
    sleep 1
    adb connect "$DEV" >/dev/null 2>&1
    sleep "$TADB_SLEEP"
  done
  tadb_ok || TADB_DEAD=1
  return 1
}

# 前置闸：设备彻底不可达时给出可操作的提示并以退出码 2 退出
# （退出码 2 在三个脚本里统一表示"前置不满足"，不与判定结论混淆）
tadb_require() {
  if ! tadb_ensure; then
    printf 'FAIL  电视不可达（%s）。这台机器的 adbd 会随机掉线，请：\n' "$DEV" >&2
    printf '        1) 确认电视没进待机（待机后 WiFi adb 会关）；\n' >&2
    printf '        2) adb kill-server && adb connect %s；\n' "$DEV" >&2
    printf '        3) 仍不行就在电视 设置→开发者选项 里重开 USB 调试。\n' >&2
    printf '        当前 adb devices：%s\n' "$(adb devices | awk 'NR>1 && NF{printf "%s(%s) ", $1, $2}')" >&2
    exit 2
  fi
}
