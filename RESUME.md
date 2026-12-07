# RESUME — 新会话快速接手卡

> 更新：2026-12-07。旧会话（codex `01a12f98…`，2026-11-28 → 12-06）因请求体涨到 42 MiB
> 触发网关 16 MiB 硬拒（413）无法继续；根因已修（本机 `~/.codex/config.toml` 补了
> `model_context_window=1000000` / `model_auto_compact_token_limit=400000`），新会话不会再撞。
> 完整历史见 [`HANDOFF.md`](HANDOFF.md)（**v54，5174 行**）；旧 rollout 在
> `~/.codex/sessions/2026/11/28/rollout-2026-11-28T19-14-21-01a12f98….jsonl`。
> 本卡只放接手必需信息，**开新会话先读这里，HANDOFF 按需分节读，别整篇贴进对话**。

## 项目一句话
dvpack = Python + SwiftUI 的影视打包/电视播放工具链；主线是 Jellyfin 交付包的
字幕补全、tvOS App 的焦点滚动性能与 LAN 真机验收。

## 仓库状态（2026-12-07）
- 分支 `fix/lan-address`，HEAD `226bdc1`，**工作区干净**，已与 `origin/fix/lan-address` 同步。
- 近期提交：`226bdc1` v54 工具性事实 + 字幕枚举上限解释；`ea796a8` 抽出带重连的 adb 层；
  `53520c5` v53 字幕元数据无损实证。旧卡里说的「4 个未提交改动」已全部提交，作废。

## 已确认的事实（别再重复验证）
1. **字幕三形态真机实测（v51 已验收）**：推翻 v50「字幕都不可选」——根因是
   `verify-subtitle-tv.sh` 的 intent 没指向播放 Activity，弹了选择器导致播放器没起来。
   修好后：原始 MKV 可选 7 条、MP4 内嵌 2 条、MP4+外挂 SRT 2 条。
   **结论：带字幕的片子直接交付原 MKV，不必重封装。**
2. **重封装字幕元数据无损（v53）**：42 条轨、11 条 name、语言集合、Default/Forced 与源一致。
   TV 少列字幕轨**不是打包丢东西**；v52 的两条相关推测已撤回。
3. **本机 HTTP 代理污染 LAN 探测（v54）**：`HTTP_PROXY=HTTPS_PROXY=ALL_PROXY=http://127.0.0.1:1082`，
   对不可达机器 `curl` 会返回假的 **503**（代理自己应答）。探测一律 `curl --noproxy '*'`
   或 `nc -z -G 3 <ip> <port>`。海康 NAS `192.168.1.103` **主机活着**（ping 30–72ms），
   只是 8200 等服务未起，别再写成「不可达」。
4. **App 修复已提交**：非 DV 源被误套 DV 判据（`native_command` 无条件 `-tag:v dvh1`），
   改为仅 DV 源才加。
5. **工具加固**：新增 `scripts/tv-adb.sh`（带重连的 adb 调用层），三个验收脚本已接入；
   修掉读命令把 stderr 混进 UI 解析的隐患。

## 待办（按优先级）
1. **片名太长看不全**（用户 12-06 11:17 的原话，仍未处理）：在 tvOS 卡片视图找展示片名的
   Text，处理截断/换行/缩放。这是新会话最该先接的点。
2. **tvOS 焦点滚动**：中位数 17ms（60fps），p90≈67ms 尖峰、`nil↔有效` 循环；
   定位到 `seedDefaultFocus` / `.onChange(of: shownIdsKey)` 反复设焦点，预取/模糊/阴影 A/B
   均非主因。最后在改「背景图先低分辨率预模糊再放大」，**尚未验证**。
3. **字幕真机计数缺口**：电视当前不可达，v54 §3 留有实验设计，等电视上线补。
4. `subfetch.py` 时间轴偏移 bug：参照 cue <20 时仍偏移导致字幕变 `00:00:00.001`；
   修法已定（`< MIN_REF_CUES_FOR_OFFSET(20)` 不偏移），但 `tools/subfetch.py` 在 gitignore，
   **NUC9 部署包是旧版**，重打包要带上。
5. `9f9b3fe7…`（The.Beast.in.Me S01E06）英文 525 条字幕已进缓存，待用户定时机 purge
   （`/jf/purge?id=9f9b3fe7…` 会中断正在播的片）——**用户还没回答「现在/看完再」**。
6. `_MIN_SUB_CUES` 的 4 场景断言未落成单测；续播路径触发不了在线字幕腿（见 HANDOFF v51 末尾）。
7. 另有 7 个 20–42 MiB 的旧 Codex 肥胖会话未清理；压缩阈值已补，但旧会话仍占空间。

## 环境提醒
- App api_key 20:52 已 401（新登录踢旧 token 的老现象）；marker 里的 `name` 是片名可靠来源。
- 磁盘 89Gi / 90%，回收站已空。
- HANDOFF v54 开头两节是全局性事实（代理、字幕枚举上限），务必先看。
