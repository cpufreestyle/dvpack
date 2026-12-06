# RESUME — 新会话快速接手卡

> 旧会话（codex `01a12f98…`，2026-11-28 → 12-06）因请求体涨到 42 MiB 触发网关
> 16 MiB 硬拒（413），无法继续。完整历史见 [`HANDOFF.md`](HANDOFF.md)（v51，4897 行）
> 与 codex rollout `~/.codex/sessions/2026/11/28/rollout-2026-11-28T19-14-21-01a12f98….jsonl`。
> 本卡只放接手必需信息，**开新会话后先读这里，不要重贴旧对话**。

## 项目一句话
dvpack = Python + SwiftUI 的影视打包/电视播放工具链；当前主线是 Jellyfin 交付包的
字幕补全与 tvOS App 的焦点滚动性能。

## 最近在做的事（12-06）
1. **字幕三形态真机实测（已验收）**：推翻 v50「字幕都不可选」的结论——根因是
   `verify-subtitle-tv.sh` 的 intent 没指向播放 Activity，弹了选择器导致播放器没起来。
   修好后真机实测：原始 MKV 可选 7 条、MP4 内嵌 2 条、MP4+外挂 SRT 2 条。
   **结论：带字幕的片子直接交付原 MKV，不必重封装。**
2. **App 修复**：非 DV 源被误套 DV 判据（`native_command` 无条件加 `-tag:v dvh1`），
   已改为仅 DV 源才加。`~/native.py` 有未提交改动。
3. **tvOS 焦点滚动性能**：中位数 17ms（60fps），但 p90≈67ms 尖峰、焦点 `nil↔有效`
   循环。定位到 `seedDefaultFocus` / `.onChange(of: shownIdsKey)` 反复设焦点；预取、
   模糊、阴影 A/B 均非主因。最后在改「背景图先低分辨率预模糊再放大」，**尚未验证**。
4. **用户最后一句话（11:17）**：「视频的名字有些太长，看不全，对不对？」——
   一个 UI 问题（片名截断），**未处理**，是新会话最该先接的点。

## 待办（未提交/未完成）
- git 未提交：`HANDOFF.md`、`dvpack/native.py`、`scripts/verify-subtitle-tv.sh`、`tests/test_native.py`
  → 先 `git -C "/Users/a1-6/AI Shared/repo/dvpack" status`，确认是否要提交。
- **片名太长看不全**（用户最新诉求）：在 tvOS 卡片视图找展示片名的 Text，处理截断/换行/缩放。
- `subfetch.py` 时间轴偏移 bug：参照 cue <20 时仍做偏移导致字幕变 `00:00:00.001`，
  修法已定（`< MIN_REF_CUES_FOR_OFFSET(20)` 不偏移）但 `tools/subfetch.py` 在 gitignore，
  **NUC9 部署包里是旧版**，重打包要带上。
- `9f9b3fe7…`（The.Beast.in.Me S01E06）英文 525 条字幕已进缓存，待用户定时机 purge
  （`/jf/purge?id=9f9b3fe7…`，会中断正在播的片）——**用户还没回答「现在/看完再」**。
- `_MIN_SUB_CUES` 的 4 场景断言未落成单测；续播路径触发不了在线字幕腿（见 HANDOFF v51 末尾）。

## 环境提醒
- App api_key 20:52 已 401（新登录踢旧 token 的老现象）；marker 里的 `name` 是片名可靠来源。
- 完整上下文读 `HANDOFF.md` 的「## 当前状态与待办」各段，**按需读，别整篇贴进对话**。
