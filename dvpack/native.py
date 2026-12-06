"""原生播放器链路：片库审计 + 单文件 MP4 重封装（不切 HLS、不起服务）。

链路出处：`cpufreestyle/tcl-q10g-tv-opt`，2026-11-22 真机验收、2026-11-28 复核。
那台 TCL Q10G 的显示接口对第三方 App 只暴露 SDR（`supportedColorModes [0]`），
Nova 强制 DV 模式无效、Kodi 21.3 播放即 SIGSEGV；**唯一点亮杜比视界徽标的入口是
电视自带的媒体中心**，而它要求片源的容器与 SPS VUI 都把色彩说清楚：
limited range + BT.2020/PQ/BT.2020nc + `dvh1`/`dvcC`。原片 `color_range=pc`
（full range）的直接后果就是「画面偏色 + 徽标不亮」。

这与 Apple/HLS 那条链的口径**相反**，别混用：
  · Apple tvOS（`dvpack pack`）：init 段色彩留白，交给带内 RPU（见 remux 模块注释）；
  · 电视原生播放器（本模块）：色彩三件套必须显式签满，range 必须拉回 tv。
两者共用 `remux.colorimetry_flags()` / `remux.dv_signalling_bsf()` 这唯一实现，
差异只在输出形态：这里是**一个完整 MP4**，放回 NAS 让电视直接浏览。

2026-11-28 实验室闭环（本机 ffmpeg 8.1.2 + dovi_tool，输入是真 DV P5 流）：
  1. 把已验收样本降级成 `color_range=pc` 的 MKV，复现原片缺陷；
  2. 用本模块的命令重封装：ffprobe 复读 `tv + bt2020nc/smpte2084/bt2020`，
     DOVI record 与样本逐字段相同（P5 L7 rpu=1 el=0 bl=1 compat=0）；
  3. `dvpack init <产物>` 通过：sample entry `dvh1`、配置 box `dvcC`、
     hvcC 自带参数集 [32,33,34]；
  4. 产物 8s 窗口 `dovi_tool extract-rpu` 提出 58909 字节 RPU——带内元数据没丢。

> 顺带修正 dvpack 里的旧结论：`remux` 与 `bmff` 的注释都写着「ffmpeg 写的是俗名
> `dvvC`」，实测 ffmpeg 8.1.2 在 `-tag:v dvh1 -strict unofficial` 下写的就是规范名
> `dvcC`（`dvpack init` 复读证实）。老版本才需要 `p5` 的转签补救。
"""

from __future__ import annotations

import csv
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import remux
from .bmff import moov_is_front, parse_file
from .probe import NotProbeable, SourceInfo, probe
from .tools import DOVI_TOOL, FFMPEG, ffmpeg_timeout, require

#: 会被扫进片库的扩展名。Jellyfin/NAS 上 DV 片源就这几种容器。
MEDIA_EXTS = frozenset({".mkv", ".mp4", ".m4v", ".mov", ".ts", ".webm"})

#: moov 前置（faststart）。它管的是**起播速度与进度条可用性**：
#: moov 是索引（时长/采样表），排在 mdat 之后时，走网络渐进拉取（HTTP / SMB 流式）
#: 的播放器必须先把整个文件拉下来才能建索引 → 起播慢、进度条拖不动。
#: 2026-11-29 真机复核（MAGE20-A1）：**本地文件**即使 moov 在尾也能播完、也能续播，
#: 所以 faststart 不是断点续播的唯一开关；真正的开关在电视端（见 TV_RESUME_RULES）。
#: 同日实测：真机验收样本 tcl-dv-fixed-30s.mp4 的 moov 在文件头（ftyp/moov/free/mdat），
#: 而 native 工具的产物 moov 落在文件尾（ftyp/free/mdat/moov）——两者在起播/seek 上不是一回事。
FASTSTART_FLAGS = ("-movflags", "+faststart")

#: ffprobe 的 format_name 里出现任一子串即认为是 MP4 家族（能拆 stsd 才有 fourcc/dvC 可判）
_MP4_HINTS = ("mp4", "mov", "isom", "m4v", "3gp")

#: 验收口径：limited range + BT.2020/PQ/BT.2020nc
TARGET_RANGE = "tv"
TARGET_COLOR = remux.DV_P5_COLORIMETRY

#: 产物名后缀。带后缀是为了批处理时绝不和原片同名，也不会有覆盖风险。
DEFAULT_SUFFIX = "-dv"

#: RPU 带内普查只抽前 N 秒（整片扫太慢，RPU 逐帧存在，抽样足够判死）
RPU_WINDOW_SECONDS = 8.0

ACTION_FIX = "fix"
ACTION_OK = "ok"
ACTION_SKIP = "skip"
ACTION_ERROR = "error"


@dataclass(frozen=True)
class NativeVerdict:
    """一个文件在「原生播放器」口径下的判定。

    action: fix=要重封装 / ok=已合规 / skip=本来就不该进这条链 / error=探测失败
    reasons: 需要动的项（fix）或不动的理由（skip），逐条可读。
    duration: 片长（秒），0 = 探测不到。
    moov_front: moov 是否排在 mdat 之前；None = 判不出来或与本判据无关。
    sub_note: 字幕交付形态说明；空 = 源无字幕轨。非空表示**重封装会动到字幕**，
              给出该片的字幕形态建议（2026-12-06 真机实测：内嵌 mov_text 与同名
              外挂 SRT 都能选，但原 MKV 能列出的轨最多）。不改变 action，只作提示。
    """

    action: str
    reasons: tuple[str, ...] = ()
    container: str = ""
    colour: str = ""
    dovi: str = ""
    signalling: str = ""
    duration: float = 0.0
    moov_front: bool | None = None
    sub_note: str = ""

    @property
    def needs_fix(self) -> bool:
        return self.action == ACTION_FIX


def _is_mp4ish(source: SourceInfo) -> bool:
    fmt = source.format_name.lower()
    return any(hint in fmt for hint in _MP4_HINTS)


def _subtitle_caveat(source: SourceInfo) -> str:
    """源带字幕时给出交付风险提示（只提示，不改 action）。

    依据是 2026-12-06 真机实测（见 scripts/verify-subtitle-tv.sh 的完整判定矩阵）：
      · 这台电视的原生播放器**能选** MP4 内嵌 mov_text 字幕轨（实测列出 2 条可选）——
        ⚠️ 2026-12-05 那次「内嵌字幕不可选」是**探针假阴性**：intent 没指向播放
        Activity，系统弹了「选择应用」→ 播放器根本没起来 → 菜单里当然没有字幕项。
        修正后（intent 带 -n + TAB 导航 + ENTER 展开字幕列表）三形态全部可选。
      · 仍存在的真限制：换 tx3g 不存在（ffmpeg 无 tx3g 编码器，只做 mov_text）；
        保 MKV 塞 mov_text 不行（matroska muxer 拒）。
    图像字幕更直接：MP4 装不下，重封装会**整条丢掉**。
    """
    subs = getattr(source, "subtitle_streams", ()) or ()
    if not subs:
        return ""
    text_n = sum(1 for s in subs if s.is_text)
    img_n = len(subs) - text_n
    parts = []
    if text_n:
        parts.append(
            f"源有 {text_n} 条文本字幕轨：重封装后转成 MP4 内嵌 mov_text，"
            "本机原生播放器**可选**（2026-12-06 真机实测）；但原 MKV 能列出更多轨"
            "（实测 7 vs 2）"
        )
    if img_n:
        names = "/".join(
            sorted({(s.codec or "图像") for s in subs if not s.is_text})
        )
        parts.append(
            f"源有 {img_n} 条图像字幕轨（{names}）：MP4 装不下，重封装会整条丢掉"
        )
    return "；".join(parts) + "。带字幕片优先交付原 MKV（实测轨数最多），重封装版可作备选（见 scripts/verify-subtitle-tv.sh）"


def classify(
    source: SourceInfo,
    dv_box: str = "",
    sample_entry: str = "",
    moov_front: bool | None = None,
) -> NativeVerdict:
    """按原生播放器口径判定；`dv_box` / `sample_entry` 来自 bmff 拆 moov（非 MP4 传空）。

    `moov_front` = moov 是否排在 mdat 之前（faststart 形态）：
      · True  → 索引在前，起播快、网络流式拉取下进度条可拖；
      · False → 索引在文件尾，走**网络渐进拉取**（HTTP / SMB 流式）时播放器得先把
        整个文件拉下来才能建索引，起播慢、进度条可能拖不动 → 判 fix；
        ⚠️ 2026-11-29 真机复核：本地文件（可随机读）即使 moov 在尾也能播完、也能续播，
        「moov 在尾 = 不能续播」是旧结论，别再这么说。
      · None  → 判不出来或与本判据无关（非 MP4 容器），不据此下结论。
    """
    video = source.video
    dovi = video.dovi
    colour = (
        f"{video.color_range or '?'}/{video.color_primaries or '?'}/"
        f"{video.color_transfer or '?'}/{video.color_space or '?'}"
    )
    base = dict(
        container=source.format_name,
        colour=colour,
        dovi=str(dovi),
        duration=source.duration,
        moov_front=moov_front,
        sub_note=_subtitle_caveat(source),
    )

    if video.codec != "hevc":
        # 电视的 media_codecs 还列了 AVC/AV1 的 DV 解码器，但那条路在这台机器上没验收过
        return NativeVerdict(
            ACTION_SKIP, (f"视频轨是 {video.codec or '?'}，原生链路只验过 HEVC 单层 DV",), **base
        )
    if dovi is None:
        # fourcc 已经写成 dvh1 / 容器里还有 dvC box，却没有 DOVI record：
        # 这是「被 naive 的 ffmpeg copy 洗过一遍」的形态——2026-11-28 实测，
        # 源是已验收样本，`-c copy -tag:v dvh1` 不给 `-strict unofficial`
        # 会把 dvcC 静默丢掉（ffprobe 复读只剩 fourcc=dvh1、无 side data）。
        # 带内 RPU 还在码流里，要重封装补回 box，不能当非 DV 跳过。
        if sample_entry in ("dvh1", "dvhe") or dv_box:
            return NativeVerdict(
                ACTION_FIX,
                ("容器里没有 DOVI configuration record（dvcC 丢失），"
                 "但 fourcc 是 DV 写法——带内 RPU 可能仍在，需重封装补回 box",),
                **base,
            )
        return NativeVerdict(ACTION_SKIP, ("无 DOVI configuration record，不是杜比视界片源",), **base)
    if not dovi.rpu_present:
        return NativeVerdict(ACTION_SKIP, ("RPU 缺失：重封装也点不亮，电视只会当普通 HDR",), **base)
    if not dovi.is_single_layer:
        return NativeVerdict(
            ACTION_SKIP,
            (f"Profile {dovi.profile} 带增强层（双层），要先丢 EL 才能进这条链",),
            **base,
        )
    if dovi.profile not in (5, 8):
        return NativeVerdict(
            ACTION_SKIP, (f"Profile {dovi.profile} 不在验收范围（只验过 5 / 8）",), **base
        )

    reasons: list[str] = []
    if not _is_mp4ish(source):
        reasons.append(f"容器是 {source.format_name or '?'}，原生播放器要 MP4")
    if (video.color_range or "").lower() != TARGET_RANGE:
        reasons.append(
            f"color_range={video.color_range or '未声明'}"
            "（full range / 未声明会让原生播放器偏色且不亮标，必须签 tv）"
        )
    got = (video.color_primaries, video.color_transfer, video.color_space)
    if any(not v for v in got) or got != TARGET_COLOR:
        reasons.append(
            "色彩三件套 "
            f"{got[0] or '?'}-{got[1] or '?'}-{got[2] or '?'} ≠ "
            f"{TARGET_COLOR[0]}-{TARGET_COLOR[1]}-{TARGET_COLOR[2]}"
        )
    if sample_entry and sample_entry != "dvh1":
        reasons.append(f"sample entry 是 {sample_entry}，不是 dvh1")
    if dv_box and dv_box != "dvcC":
        reasons.append(f"DV 配置 box 是 {dv_box}，要规范名 dvcC")
    if moov_front is False:
        reasons.append(
            "moov 排在 mdat 之后（索引在文件尾）：走网络渐进拉取（HTTP/SMB 流式）时"
            "播放器要读完整个文件才能建索引，起播慢、进度条可能拖不动，"
            "要重封装成 moov 前置（本地文件实测仍可播可续播）"
        )
    if dovi.profile == 8:
        reasons.append(
            "Profile 8：这台电视只真机验收过 P5；产物按源签 dvcC 未转签 P5，"
            "先当试验片看待"
        )

    signalling = f"{sample_entry or '（无 fourcc）'}+{dv_box or '（无 dvC）'}"
    if reasons:
        return NativeVerdict(ACTION_FIX, tuple(reasons), signalling=signalling, **base)
    return NativeVerdict(ACTION_OK, (), signalling=signalling, **base)


def inspect(path: str | Path) -> NativeVerdict:
    """探测一个文件：ffprobe 读色彩/DV record，MP4 再拆 moov 读 fourcc 与 dvC box。

    拆 moov 只做有界读（`bmff.parse_file` 只把 moov 读进内存），扫全库不会把整片拖一遍。
    MP4 还要看 moov 是否排在 mdat 之前（faststart）——它决定走网络渐进拉取时的起播速度
    与进度条可用性（2026-11-29 真机复核：本地文件不受影响，见 FASTSTART_FLAGS 注释）。
    """
    path = Path(path)
    try:
        source = probe(path)
    except (NotProbeable, FileNotFoundError, OSError) as exc:
        return NativeVerdict(ACTION_ERROR, (f"探测失败：{exc}",))
    dv_box = sample_entry = ""
    moov_front: bool | None = None
    if _is_mp4ish(source):
        report = parse_file(path)
        video = report.video
        if video is not None:
            dv_box = video.dv_box or ""
            sample_entry = video.sample_entry_type or ""
        moov_front = moov_is_front(path)
    return classify(source, dv_box, sample_entry, moov_front)


#: 电视端「断点续播」的真机实测规则（2026-11-29，型号 MAGE20-A1 / com.tcl.ui_mediaCenter）。
#: 这些是**电视的行为**，dvpack 只能适配、不能改——写在这里是为了让判定、文档、
#: 验收脚本同源，别各处各说一套。
TV_RESUME_RULES: tuple[str, ...] = (
    "书签由电视端写，触发条件是**切后台（HOME）**，不是关闭播放器（BACK）："
    "实测 HOME 后重进从上次位置继续（78.5s→78.9s，两次独立复现），"
    "BACK 关闭后重进从头播（4 次复现一致）。用 BACK 关掉播放器 = 不留书签",
    "书签按**文件绝对路径**记（toFileUri）→ 产物挪位置/改名 = 换书签名，续播归零",
    "书签只在电视浏览得到的共享里生效 → 产物必须落在电视能看到的共享**内部**",
    "moov 是否前置对**本地文件**的续播无影响（本地可随机读，moov 在尾也能续上）；"
    "它决定的是**网络渐进拉取**（HTTP / SMB 流式）下的起播速度与进度条可用性",
)


@dataclass(frozen=True)
class ResumeCheck:
    """一个文件在「电视断点续播」上的就绪度。

    ready 只覆盖 dvpack 能负责的部分（DV 信令口径、容器、moov 位置）；
    电视端那部分（书签写入时机、路径绑定）在 TV_RESUME_RULES 里。
    """

    path: str
    ready: bool
    duration: float = 0.0
    moov_front: bool | None = None
    notes: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        return "可续播" if self.ready else "不可续播"

    def describe(self) -> str:
        bits = [f"{self.status}  {self.path}"]
        if self.duration:
            bits.append(f"时长 {self.duration:.0f}s")
        if self.moov_front is True:
            bits.append("moov 前置")
        elif self.moov_front is False:
            bits.append("moov 在尾")
        for note in self.notes:
            bits.append(f"· {note}")
        return "  ".join(bits)


def resume_check(path: str | Path) -> ResumeCheck:
    """判定一个产物在电视上能不能「断点继续播」（只读，不动文件）。

    判据分工：dvpack 负责「电视会不会按 DV 片源收」与「起播/seek 是否顺畅」；
    「电视什么时候写书签、书签绑哪个路径」是电视端行为，见 TV_RESUME_RULES。
    """
    path = Path(path)
    verdict = inspect(path)
    if verdict.action == ACTION_ERROR:
        reason = verdict.reasons[0] if verdict.reasons else "未知"
        return ResumeCheck(str(path), False, 0.0, None, (f"探测失败：{reason}",))
    notes: list[str] = []
    ready = True
    if verdict.action != ACTION_OK:
        ready = False
        reason = verdict.reasons[0] if verdict.reasons else "不合规"
        notes.append(f"电视端判定为 {verdict.action}：{reason}")
    if verdict.moov_front is False:
        notes.append("moov 在文件尾：网络渐进拉取下起播慢、进度条可能拖不动（本地播放实测不影响续播）")
    return ResumeCheck(
        path=str(path),
        ready=ready,
        duration=verdict.duration,
        moov_front=verdict.moov_front,
        notes=tuple(notes),
    )


def resume_report(paths: list[Path]) -> int:
    """打印断点续播就绪度 + 电视端规则 + 验收协议；有不可续播项返回 1。"""
    files = iter_media(paths) if any(Path(p).is_dir() for p in paths) else [Path(p) for p in paths]
    if not files:
        print("没找到媒体文件")
        return 1
    bad = 0
    for path in files:
        check = resume_check(path)
        if not check.ready:
            bad += 1
        print(check.describe())
    print()
    print("电视端断点续播规则（2026-11-29 真机实测，dvpack 改不了，只能适配）：")
    for rule in TV_RESUME_RULES:
        print(f"  · {rule}")
    print()
    print("真机验收（HOME 协议，务必用 HOME 而不是 BACK）：")
    print("  scripts/verify-resume-tv.sh <电视上的文件路径> [--play 80]")
    return 1 if bad else 0


def native_command(src: Path, dst: Path, source: SourceInfo) -> list[str]:
    """重封装命令：不重编码，只把容器、fourcc、dvcC、SPS VUI 颜色签成验收口径。

    flag 全部取自 remux 的唯一实现，避免第二套 DV 信令写法漂移：
      · `DV_VIDEO_FLAGS`：`-tag:v dvh1 -strict unofficial`，少了 -strict ffmpeg 拒绝写配置盒；
      · `colorimetry_flags()`：容器层写 colr（当前口径 = 显式 BT.2020/PQ/BT.2020nc + tv）；
      · `dv_signalling_bsf(source)`：SPS VUI 重写 + MKV 源的参数集注入链。

    轨道映射按源的实际轨道数决定（2026-11-29 真片库口径）：
      · 视频只搬第 1 路（`0:v:0`）——有些发行组把封面图塞成第 2 路 mjpeg，
        一起搬会被 `-tag:v dvh1` 误标成 DV 视频流；
      · 音轨搬**全部**（`0:a?`）——多音轨片源里第 2/3 条是 2ch 降混，
        丢掉就是丢内容；电视默认仍播第 1 条主音轨；
      · 字幕：源字幕**全是文本**时一起搬，MP4 里转 `mov_text`（`-c:s mov_text`）。
        图像字幕（pgssub/dvdsub）MP4 装不下，不搬。
        ✅ **2026-12-06 真机实测：这台电视能选 MP4 里的内嵌 mov_text 字幕轨**
        （菜单里列出「字幕1 / 字幕2」；原 MKV 能列 7 条，重封装 MP4 只列 2 条）。
        ⚠️ 2026-12-05 那次「内嵌字幕不可选」是**探针假阴性**：intent 没指向播放
        Activity → 系统弹「选择应用」→ 播放器没起来 → 菜单里没有字幕项。判据要用
        UI 菜单文字（视频层是硬解 overlay，截不到），但**必须先确认播放器真的在播**。
        仍存在的真限制（实测过，别再试）：
          - 换 `tx3g`：ffmpeg **没有 tx3g 编码器**（`Unknown encoder 'tx3g'`），只有解码器；
          - 保留 MKV 容器塞 mov_text：matroska muxer 明确拒（`Subtitle codec mov_text
            is not supported`），且本仓库自带的 ffmpeg 的 matroska muxer 没有 DOVI 写入项
            （`Unrecognized option 'docl'`）。
        交付形态排序（实测轨数）：**原始 MKV（7 条）> MP4+外挂 SRT（2 条）=
        MP4 内嵌 mov_text（2 条）**。带字幕片优先交付原 MKV；重封装版可作备选。
        验收脚本：`scripts/verify-subtitle-tv.sh`。

    `-movflags +faststart` 是 moov 前置：索引排在码流之前，播放器起播即可定位任意时间点
    （走网络渐进拉取时尤其明显，索引在尾就得先把整片拉下来）。
    代价是 ffmpeg 多一遍 IO（不额外占磁盘：实测峰值 = 终值）。
    ⚠️ 它不是「断点继续播」的唯一开关——真正决定续播成立与否的在电视端，见 TV_RESUME_RULES。
    """
    bsf = remux.dv_signalling_bsf(source)
    subs = source.subtitle_streams
    text_subs = bool(subs) and all(s.is_text for s in subs)
    maps = ["-map", "0:v:0", "-map", "0:a?"]
    if text_subs:
        maps += ["-map", "0:s?"]
    argv = [
        str(require(FFMPEG)),
        "-hide_banner",
        "-v",
        "error",
        "-y",
        "-i",
        str(src),
        *maps,
        "-c",
        "copy",
    ]
    if text_subs:
        argv += ["-c:s", "mov_text"]
    # 只有 DV 源才打 DV fourcc / 签 DV 色彩口径。
    # ⚠️ 2026-12-06 实测踩到：对**非 DV** 片（海康 4K HEVC Main10）单独调
    # remux_native，产物会带 fourcc=dvh1 却没有 dvcC → inspect 直接
    # verify-fail「dvcC 丢失，但 fourcc 是 DV 写法」。批量路径不受影响
    #（classify 对非 DV 判 skip，根本不会出片），但单文件调用会踩。
    if source.video.dovi is not None:
        argv += [
            *remux.DV_VIDEO_FLAGS,
            *remux.colorimetry_flags(),
        ]
    argv += [*FASTSTART_FLAGS]
    if bsf:
        argv += ["-bsf:v", ",".join(bsf)]
    argv.append(str(dst))
    return argv


@dataclass
class NativeResult:
    src: Path
    dst: Path
    status: str  # fixed / exists / dry-run / verify-fail / failed / skipped / no-space
    verdict: NativeVerdict | None = None
    detail: str = ""


def _rpu_bytes(path: Path, seconds: float = RPU_WINDOW_SECONDS) -> int:
    """产物里带内 RPU 的字节数（抽 N 秒 → Annex-B → dovi_tool extract-rpu）。

    dovi_tool 不在 PATH 也不在 tools/bin 时返回 -1，调用方按「未复核」处理而不是失败。
    """
    try:
        tool = require(DOVI_TOOL)
    except FileNotFoundError:
        return -1
    with tempfile.TemporaryDirectory(prefix="dvnative.") as tmp:
        clip = Path(tmp) / "clip.hevc"
        rpu = Path(tmp) / "rpu.bin"
        cut = subprocess.run(
            [
                str(require(FFMPEG)), "-hide_banner", "-v", "error", "-y",
                "-t", str(seconds), "-i", str(path),
                "-map", "0:v:0", "-c", "copy", "-bsf:v", "hevc_mp4toannexb",
                str(clip),
            ],
            capture_output=True,
            text=True,
            timeout=ffmpeg_timeout(seconds * 4),
        )
        if cut.returncode != 0 or not clip.is_file() or clip.stat().st_size == 0:
            return 0
        got = subprocess.run(
            [str(tool), "extract-rpu", "-i", str(clip), "-o", str(rpu)],
            capture_output=True,
            text=True,
            timeout=ffmpeg_timeout(seconds * 4),
        )
        if got.returncode != 0 or not rpu.is_file():
            return 0
        return rpu.stat().st_size


def remux_native(
    src: Path,
    dst: Path,
    *,
    source: SourceInfo | None = None,
    dry_run: bool = False,
    force: bool = False,
    check_rpu: bool = True,
) -> NativeResult:
    """把一个文件按原生口径重封装到 `dst`。原片永远只读。"""
    dst = Path(dst)
    if dry_run:
        src_source = source or probe(src)
        return NativeResult(src, dst, "dry-run", detail=" ".join(native_command(src, dst, src_source)))
    if dst.exists() and not force:
        return NativeResult(src, dst, "exists", detail="产物已存在，加 --force 才会覆盖")

    try:
        src_source = source or probe(src)
    except (NotProbeable, FileNotFoundError, OSError) as exc:
        return NativeResult(src, dst, "failed", detail=f"探测失败：{exc}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    # 先落临时名：中途失败 / 磁盘满不会留下一个「看着像成片」的半成品骗过后面的复检，
    # 也不会污染同名的既有产物。命令必须写这个临时路径，写 dst 的复检等于自欺。
    # 后缀必须留在最后——mp4 muxer 靠扩展名猜格式，`x.mp4.part` 会直接
    # "Error opening output files: Invalid argument"（2026-11-28 实测踩到）。
    tmp_dst = dst.with_name(f"{dst.stem}.part{dst.suffix}")
    argv = native_command(src, tmp_dst, src_source)
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=ffmpeg_timeout(src_source.duration)
        )
    except subprocess.TimeoutExpired:
        tmp_dst.unlink(missing_ok=True)
        return NativeResult(src, dst, "failed", detail="ffmpeg 超时已杀")
    if proc.returncode != 0:
        tmp_dst.unlink(missing_ok=True)
        tail = (proc.stderr or "").strip().splitlines()[-1:] or ["无 stderr"]
        return NativeResult(src, dst, "failed", detail=tail[0][:300])
    tmp_dst.replace(dst)

    # 非 DV 源走通用自检：DV 判据（dvcC / RPU / DV 色彩口径）整套都不适用，
    # 套上去只会把好产物当坏产物删掉——与 v34 在 jfpack 侧修的
    # 「非 DV 源被套了 DV 判据」是同一个毛病，这里按源分流。
    if src_source.video.dovi is None:
        try:
            plain = probe(dst)
        except (NotProbeable, OSError) as exc:
            dst.unlink(missing_ok=True)
            return NativeResult(src, dst, "verify-fail", None, f"产物解析失败：{exc}")
        if not plain.video.codec:
            dst.unlink(missing_ok=True)
            return NativeResult(src, dst, "verify-fail", None, "产物没有视频轨")
        if moov_is_front(dst) is not True:
            dst.unlink(missing_ok=True)
            return NativeResult(
                src, dst, "verify-fail", None,
                "产物 moov 不在 mdat 之前（索引在文件尾），播放器无法 seek、断点续播不成立",
            )
        return NativeResult(
            src, dst, "fixed", None,
            f"{plain.format_name} {plain.video.codec} faststart=是（非 DV 源，走通用自检）",
        )

    verdict = inspect(dst)
    detail = f"{verdict.container} {verdict.colour} {verdict.signalling}"
    if verdict.action != ACTION_OK:
        dst.unlink(missing_ok=True)
        return NativeResult(src, dst, "verify-fail", verdict, "; ".join(verdict.reasons) or detail)
    # 续播前提的独立复核：inspect 里 moov 判据只影响判定（ACTION_OK 时已蕴含
    # moov 前置），但「能不能 seek」是这条链的交付点，值得再单独坐实一次，
    # 免得将来有人改了判定口径、把不能 seek 的产物当成合格品放行。
    # 判据用「必须为 True」：判不出来（None）也不放行——交付物是能给电视播的
    # 完整 MP4，连 moov 在哪都读不出来就没有交付价值。
    if moov_is_front(dst) is not True:
        dst.unlink(missing_ok=True)
        return NativeResult(
            src, dst, "verify-fail", verdict,
            "产物 moov 不在 mdat 之前（索引在文件尾），播放器无法 seek、断点续播不成立",
        )
    detail += " faststart=是"
    if check_rpu:
        n = _rpu_bytes(dst)
        if n == 0:
            dst.unlink(missing_ok=True)
            return NativeResult(src, dst, "verify-fail", verdict, "产物里抽不到带内 RPU（重封装丢了元数据）")
        if n > 0:
            detail += f" RPU={n}B"
        else:
            detail += " RPU=未复核（缺 dovi_tool）"
    return NativeResult(src, dst, "fixed", verdict, detail)


@dataclass
class AuditRow:
    path: str
    action: str
    container: str
    colour: str
    dovi: str
    signalling: str
    reasons: str
    size: int = 0
    sub_note: str = ""

    def as_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "action": self.action,
            "container": self.container,
            "colour": self.colour,
            "dovi": self.dovi,
            "signalling": self.signalling,
            "reasons": self.reasons,
            "size": self.size,
            "sub_note": self.sub_note,
        }


CSV_FIELDS = (
    "path",
    "action",
    "container",
    "colour",
    "dovi",
    "signalling",
    "reasons",
    "size",
    "sub_note",
)


def iter_media(roots: list[Path], *, exts: frozenset[str] = MEDIA_EXTS) -> list[Path]:
    """收集待扫文件：跳过隐藏项和 `_` 前缀目录（Jellyfin/dvpack 的工作目录约定）。"""
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        root = Path(root)
        if root.is_file():
            if root.suffix.lower() in exts and root not in seen:
                seen.add(root)
                found.append(root)
            continue
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            name = path.name
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            if any(part.startswith((".", "_")) for part in path.relative_to(root).parts):
                continue
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def audit_row(path: Path) -> AuditRow:
    verdict = inspect(path)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return AuditRow(
        path=str(path),
        action=verdict.action,
        container=verdict.container,
        colour=verdict.colour,
        dovi=verdict.dovi,
        signalling=verdict.signalling,
        reasons=" | ".join(verdict.reasons),
        sub_note=verdict.sub_note,
        size=size,
    )


def mirror_target(src: Path, root: Path, out_dir: Path, suffix: str) -> Path:
    """把原片在库里的相对目录结构搬到产物目录，媒体中心/刮削器看到的层级不变。

    纯字面路径运算（不碰文件系统）：root 不在 src 之下就退化成平铺，
    产物名一律带 `suffix`，绝不与原片同名。
    """
    src, root = Path(src), Path(root)
    try:
        rel_parent = src.parent.relative_to(root)
    except ValueError:
        rel_parent = Path()
    return Path(out_dir) / rel_parent / f"{src.stem}{suffix}.mp4"


def summarize(rows: list[AuditRow]) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.action] = counts.get(row.action, 0) + 1
    order = (ACTION_FIX, ACTION_OK, ACTION_SKIP, ACTION_ERROR)
    parts = [f"{a}={counts.get(a, 0)}" for a in order if counts.get(a, 0)]
    total_mb = sum(r.size for r in rows) / 1024 / 1024
    fix_mb = sum(r.size for r in rows if r.action == ACTION_FIX) / 1024 / 1024
    out = (
        f"共 {len(rows)} 个文件（{total_mb:.0f}MB）：" + " ".join(parts)
        + f"；待重封装占用 {fix_mb:.0f}MB，产物另需同等空间"
    )
    # 带字幕的单列一行：2026-12-06 真机实测——三种形态**都能选字幕**，但重封装会让
    # 可选轨变少（原 MKV 7 条 → MP4 内嵌 2 条）。所以带字幕的片子优先直接交付原 MKV，
    # 这批不该被就地替换。
    sub_rows = [r for r in rows if r.sub_note]
    if sub_rows:
        fix_sub = [r for r in sub_rows if r.action == ACTION_FIX]
        sub_mb = sum(r.size for r in sub_rows) / 1024 / 1024
        out += (
            f"\n其中 {len(sub_rows)} 部带字幕（{sub_mb:.0f}MB）——"
            "重封装会让可选字幕轨变少（原 MKV 实测 7 条 → MP4 内嵌 2 条），"
            "这类片子优先直接交付原 MKV（见 sub_note 列）"
        )
        if fix_sub:
            out += f"，其中 {len(fix_sub)} 部本会被判 fix：**先别就地替换**"
    return out


@dataclass(frozen=True)
class SpacePlan:
    """整批空间预算：产物要占多少、目标卷剩多少、够不够。

    为什么要有整批这一层：逐片守门（每片都重读「当前剩余空间」）只能保证
    「下一片装得下」，装不下时会在中途停批——**已经落盘的产物不回收**，
    磁盘被写满的那一下就很难看。整批预算是提前把账算清。
    """

    fix_count: int
    need_bytes: int          # 产物总占用（待修片总大小，-c copy 不重编码 ≈ 1.0 倍）
    free_bytes: int          # 产物目录所在卷的剩余
    reserve_bytes: int       # 要留的余量
    limited: bool = False    # 是否被 --limit 截断（只算前 N 部）

    @property
    def required_bytes(self) -> int:
        """要腾出多少：产物 + 保留余量。"""
        return self.need_bytes + self.reserve_bytes

    @property
    def enough(self) -> bool:
        return self.free_bytes >= self.required_bytes

    @property
    def shortfall_bytes(self) -> int:
        return max(0, self.required_bytes - self.free_bytes)

    def describe(self, out_dir: Path) -> str:
        gb = 1024**3
        head = (
            f"待重封装 {self.fix_count} 部，产物共需 {self.need_bytes / gb:.1f}GB"
            f"（保留 {self.reserve_bytes / gb:.0f}GB，共要腾 {self.required_bytes / gb:.1f}GB）"
        )
        if self.limited:
            head += "（受 --limit 限制，只算前 N 部）"
        where = f"产物目录 {out_dir} 所在卷"
        if self.enough:
            return f"{head}；{where}剩余 {self.free_bytes / gb:.1f}GB —— 空间够"
        return (
            f"{head}；{where}剩余 {self.free_bytes / gb:.1f}GB —— "
            f"缺 {self.shortfall_bytes / gb:.1f}GB，整批装不下"
        )


def _write_csv(path: Path, rows: list[AuditRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row.as_dict())


def plan_space(
    rows: list[AuditRow],
    out_dir: Path,
    *,
    reserve_bytes: int,
    limit: int = 0,
) -> SpacePlan:
    """算出整批的空间预算（只读，不碰文件系统除读卷剩余量）。

    `limit` > 0 时只统计前 N 部待修片——`--limit` 就是「只出前 N 部」的语义，
    预算也该按实际要出的量算，不然会报一个吓人的「缺 2TB」。
    """
    fix_rows = [r for r in rows if r.action == ACTION_FIX]
    limited = bool(limit) and len(fix_rows) > limit
    if limited:
        fix_rows = fix_rows[:limit]
    need = sum(r.size for r in fix_rows)
    return SpacePlan(
        fix_count=len(fix_rows),
        need_bytes=need,
        free_bytes=_free_bytes(Path(out_dir)),
        reserve_bytes=reserve_bytes,
        limited=limited,
    )


def add_arguments(parser) -> None:
    parser.add_argument("paths", type=Path, nargs="+", help="片库目录或单个文件（可给多个）")
    parser.add_argument("--csv", type=Path, default=None, help="审计报告写到 CSV")
    parser.add_argument("-o", "--out", type=Path, default=Path("_out/native"), help="产物目录（默认 _out/native）")
    parser.add_argument("--suffix", default=DEFAULT_SUFFIX, help=f"产物名后缀（默认 {DEFAULT_SUFFIX}）")
    parser.add_argument("--force", action="store_true", help="产物已存在时仍然重做并覆盖")
    parser.add_argument("--dry-run", action="store_true", help="只打印 ffmpeg 命令，不落盘")
    parser.add_argument("--limit", type=int, default=0, help="最多处理 N 个待修文件（0=不限）")
    parser.add_argument("--no-rpu-check", action="store_true", help="跳过带内 RPU 复核（快，但不建议）")
    parser.add_argument(
        "--reserve",
        type=float,
        default=2.0,
        help="产物目录所在卷至少保留多少 GB 空闲，不够就停批（默认 2）",
    )


def _free_bytes(path: Path) -> int:
    """产物目录所在卷的剩余空间；目录还没建就往上找到第一个存在的祖先。"""
    here = Path(path)
    for cand in [here, *here.parents]:
        if cand.exists():
            return shutil.disk_usage(cand).free
    return shutil.disk_usage("/").free


def run_from_args(args, *, fix: bool) -> int:
    """audit 与 native 共用一条扫描链：audit 只报，native 在报的基础上真出片。"""
    files = iter_media(args.paths)
    if not files:
        print("没找到媒体文件（只扫 " + ", ".join(sorted(MEDIA_EXTS)) + "，且跳过 . / _ 目录）")
        return 1

    rows: list[AuditRow] = []
    results: list[NativeResult] = []
    fixed = 0
    reserve_bytes = int(args.reserve * 1024**3)
    stopped = ""

    # 先只读扫一遍，把判定与大小都拿到手，才能在**动手之前**把空间账算清。
    # 之前是先出片后报账，等于事后才告诉用户磁盘不够——那时已经白跑了一遍。
    for path in files:
        row = audit_row(path)
        rows.append(row)
        label = row.action
        extra = f" [{row.colour}]" if row.action == ACTION_FIX else ""
        print(f"{label:>6}  {path}  {row.reasons or row.signalling}{extra}")
        if row.sub_note:
            print(f"        ⚠ 字幕：{row.sub_note}")

    plan = plan_space(rows, args.out, reserve_bytes=reserve_bytes, limit=args.limit)
    print(plan.describe(args.out))
    if fix and not plan.enough and not args.dry_run:
        # 空间不够就别开跑：跑一半停批，磁盘写满的那一下比现在说清楚更难受。
        # 原片一律不动，本命令还没开始出片，所以也没有产物需要回收。
        # 这行走 stdout（不是 stderr）：它是正常的流程反馈，混在 stderr 里
        # 会因为缓冲差异而插到别处去，输出顺序乱掉。
        print(
            f"STOP   空间不足，不开跑：缺 {plan.shortfall_bytes / 1024**3:.1f}GB。"
            f"换 -o 指向空间更足的卷，或用 --limit 先出前几部。"
        )
        if args.csv:
            _write_csv(args.csv, rows)
            print(f"报告：{args.csv}")
        return 1

    for path, row in zip(files, rows):
        if not fix or row.action != ACTION_FIX:
            continue
        if args.limit and fixed >= args.limit:
            if fixed == args.limit:
                print(f"SKIP   已达 --limit {args.limit}，后面的待修文件只列不修")
            continue
        if stopped:
            continue
        root = next((r for r in args.paths if Path(r).is_dir() and path.is_relative_to(Path(r))), path.parent)
        dst = mirror_target(path, root, args.out, args.suffix)
        if not args.dry_run:
            free = _free_bytes(dst.parent)
            if free < row.size + reserve_bytes:
                stopped = f"磁盘余量 {free / 1024**3:.1f}GB 装不下 {path.name}（需要 {row.size / 1024**3:.1f}GB + 保留 {args.reserve:g}GB），本批停在这里"
                print(f"STOP   {stopped}")
                continue
        res = remux_native(
            path,
            dst,
            dry_run=args.dry_run,
            force=args.force,
            check_rpu=not args.no_rpu_check,
        )
        results.append(res)
        print(f"{res.status:>8}  {res.src.name} → {res.dst}  {res.detail}")
        if res.status == "fixed":
            fixed += 1
        elif res.status in ("failed", "verify-fail"):
            print("         （产物已丢弃，原片未动；原因见 detail）", file=sys.stderr)

    print(summarize(rows))
    if fix:
        done = sum(1 for r in results if r.status == "fixed")
        dry = sum(1 for r in results if r.status == "dry-run")
        if args.dry_run:
            print(f"dry-run：{dry} 条命令待执行，未落盘。去掉 --dry-run 即出片。")
        else:
            print(f"重封装完成 {done} 个，产物在 {args.out}；原片一律未改动。")
    if args.csv:
        _write_csv(args.csv, rows)
        print(f"报告：{args.csv}")
    bad = [r for r in rows if r.action == ACTION_ERROR] + [r for r in results if r.status not in ("fixed", "exists", "dry-run")]
    return 1 if (stopped or bad) else 0
