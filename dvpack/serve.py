"""局域网 HLS 服务：Apple TV 上的 AVPlayer 只能从 HTTP 地址取流。

只服务打包产物，不做发现/浏览。三件事必须对，否则端上表现是"起播就卡"或"根本不播"：
MIME 类型、单区间 Range、列表与分片不同的缓存策略。
"""

from __future__ import annotations

import ctypes
import errno
import math
import os
import socket
import shutil
import subprocess
import sys
import time
import traceback

try:  # Windows 没有 resource 模块；抬 fd 上限只对 POSIX 有意义
    import resource
except ImportError:  # pragma: no cover
    resource = None  # type: ignore[assignment]
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import json
import re
import threading
from urllib.parse import parse_qs, urlsplit

from .jfpack import JfPackError, pack_source
from .bmff import init_stream_compatible
from .p5 import ResignError
from .poster import (
    DEFAULT_IMG_Q,
    DEFAULT_IMG_W,
    GOOD_ENOUGH,
    IMG_CACHE_SUBDIR,
    IMG_MAX_BYTES,
    frame_candidates,
    frame_score,
    img_cache_path,
    img_size_params,
    parse_signalstats,
    resized_image_url,
)
from .probe import NotProbeable, ffprobe_json, parse_probe_json
from .remux import FFMPEG, VIDEO_AUDIO_MAPS, VIDEO_ONLY_MAPS, RemuxError
from .speed import SpeedRegistry
from .tools import require, robust_rmtree
from .subsource import SubtitleResolution

# Windows 的注册表常把 .m3u8 映射成乱七八糟的类型，所以不用 mimetypes，显式给表。
MIME_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".mp4": "video/mp4",
    ".m4s": "video/iso.segment",
    ".vtt": "text/vtt",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json",
}

FULL, PARTIAL, UNSATISFIABLE = "full", "partial", "unsatisfiable"

# /jf/pack：Jellyfin 片源按需打包端点。电视侧只出一个地址，片源在 Jellyfin
# （Docker）里、容器是 mkv、AVPlayer 不认——由这个端点现打现取。
JFPACK_PATH = "/jf/pack"
JFPURGE_PATH = "/jf/purge"
#: 坏源探测：GET /jf/probe?src=<匿名静态流>[&id=<itemId>]
#:
#: App 侧判「0 流坏片」只是 **Jellyfin 的解析器**读不出流，不等于文件真坏了：
#: DV / 异常 moov 这类 ffmpeg 能读、Jellyfin 读不了的源是存在的。所以坏源先探
#: 后修：ffprobe 直读 src（http 输入只发 Range 请求，5GB 的 MKV 实测 0.6s），
#: 回答「能不能重新封装」。ok=false 的绝大多数是全零/截断文件——重封装救不了，
#: 只能重新下载，App 据此提示并允许用户隐藏。
JFPROBE_PATH = "/jf/probe"
#: 按需取某片的字幕文本：GET /jf/subs?src=<匿名静态流>[&id=<itemId>]
#:
#: 为什么需要：App 走 Jellyfin 直连流时字幕没有 .vtt 可用，只能自己找。App 用
#: Jellyfin **条目接口**列字幕轨，未必列全——实测同一部片 dvpack 用 ffprobe 拿到
#: 英文 703 条，App 从条目接口只拿到 1 条 → 用户看到「双语没了英语」。
#: 这里把 dvpack 的权威取法（ffprobe 源文件 + L1/L2 缓存）暴露给 App 用。
JFSUBS_PATH = "/jf/subs"


def _redact_secrets(text: str) -> str:
    """把探测错误里的 api_key 等凭据抹掉再回给客户端。

    ffprobe 的报错原文带完整 URL（含 api_key）；这段会进 App 的弹窗与遥测日志，
    不能把密钥原样抛出去。
    """
    return re.sub(r"(api_key=)[^&\s\"']+", r"\1***", text)
#: 只读诊断端点：把每个客户端的实测吞吐与当前窗口回给运维/客户端。
SPEED_PATH = "/__speed"
# /jf/poster：Jellyfin 侧无 Primary 海报图的条目（现场 5 部）由 serve 从
# 片源抽一帧兜底，落 _posters/<id>.jpg。电视侧 posterURL 取不到 tag 时
# 回落这个端点；首请求后台抽帧先回 404，下次进片库页海报即在。
JFPOSTER_PATH = "/jf/poster"
# /jf/img：Jellyfin 主海报的墙卡尺寸代理。全库 65 部有 Primary 海报共
# 14.7MB（46 张 16:9 剧照 + 9 张 2:3 海报），电视墙卡在 4K 面板上只
# 400~600px 宽——原图九成字节被客户端当场缩掉。这个端点按 600 宽 q88 向
# Jellyfin 要缩放图，落 _posters/img/<id>_600w_q88.jpg，一墙从 14.7MB 降到
# ~3.1MB（实测省 79%）；上游 404（无 Primary 图）透传，客户端回落 /jf/poster。
JFIMG_PATH = "/jf/img"
ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SECONDS_LIMITS = (1.0, 600.0)
# True = first pack a short segment so the TV starts instantly, then
# upgrade to full duration in the background (parallel).
INSTANT_FIRST = True
# 首包预览时长：AVPlayer 等 /jf/pack 的 302 有超时，全片打包太慢会让电视
# 直接放弃（「点片没反应」）。先打这个长度让播放器秒起播，全片后台补。
WARM_PACK_SECONDS = 180.0
# 秒开通道：未命中缓存时先只打这么长，几秒内就能 302 让 AVPlayer 起播；
# 全片随后由后台并行补。电视不会因为等打包而黑屏/无反应。
# 2026-10-03：300.0 是「假秒开」——按 24Mbps 的 4K DV 片算，300 秒源
# 要拉 750MB，实测 20s+ 才落 playlist，AVPlayer 等 302 超时就掐连接
# （serve 日志里是 BrokenPipeError），真机症状「点片没反应/播放失败」。
# 20 秒源约 2~4 秒出片，够播放器起播又不让它等。
# 2026-11-07 实测：20 秒包 5s 出 302、60 秒包 14s 出 302（瓶颈是 ffmpeg
# 启动 + Jellyfin 首字节，与时长近似线性）。9 秒的起播退化对「打开速度」
# 不划算，故保持 20 秒；「只有 20 秒」改由客户端在 stub 结束时探测
# playlist 是否变长、全片换装完成后 seek 续播解决（dvplay PlayerModel）。
# 2026-11-07 修正：续播已完全落在服务端——stub 砍掉截断尾段后开环成 EVENT，
# 全片打包期间 _grow_playback 把已封段逐个并进在播包（见
# _align_stub_to_full_pack）。客户端不需要自己 seek，之前那条作废。
INSTANT_PACK_SECONDS = 20.0

# 在线字幕触发阈值：某语言 cue 条数低于此值视为"缺"。Jellyfin 重导入会留
# 1 条 48B 的残轨（9f9b3fe7 现场），按语言名判定永远不触发；正常字幕
# 至少几十条，3 条是安全线。
_MIN_SUB_CUES = 3

# pack_source 的已知失败面。catch 不全就会炸穿连接——真链路实测过：
# NotProbeable 穿堂而过，客户端只收到 http 000，serve 日志只剩半截。
# 2026-09-26：launchd 出站被 TCC 拦成 EHOSTUNREACH，就是这个报文形状。
PACK_ERRORS = (JfPackError, NotProbeable, RemuxError, ResignError, ValueError)

_PACK_LOCKS_GUARD = threading.Lock()
# renew counter: item_id -> playlist reload count
_RENEW_GUARD = threading.Lock()
_RENEW_COUNT: dict[str, int] = {}
# renew attempts per item in this process. 全片打包失败（磁盘满 / 上游抽风）时
# marker 停在预热口径，旧代码每 6 次列表重载就再试一遍全片——实测这就是
# 「连点几部片就把盘吃到 100%」的推手，必须按 item 限额。
_RENEW_TRIES: dict[str, int] = {}
_PACK_LOCKS: dict[str, threading.Lock] = {}

# 全片打包（秒开后补 / 续期换装）的全局并发闸。2026-10-04 深夜事故：34 个
# worker 同时拉流，Jellyfin(nuc9) 被压到逐个断流，中继把截断 body 当干净
# EOF 转发，ffmpeg 正常退出、产出 24 秒「全片」毒包。规矩：同一 item 只允许
# 一个 worker，全局最多 2 路 ffmpeg。信号量恒在 item 锁外层（锁序一致，
# 不会和 _jf_pack 的持锁路径打结）。
_FULL_PACK_SEM = threading.BoundedSemaphore(2)
_FULL_PACK_GUARD = threading.Lock()
_FULL_PACK_INFLIGHT: set[str] = set()

# 在线字幕腿（subfetch 公网抓取）的同 item 去重：一部片同时只跑一个抓取
# worker。与 _FULL_PACK_INFLIGHT 同一套思路——点了又点不该攒下一堆线程。
_ONLINE_GUARD = threading.Lock()
_ONLINE_INFLIGHT: set[str] = set()
def _src_fingerprint(src: str) -> str:
    """缓存指纹不带 api_key：token 是会过期的秘密，不落盘。"""
    parts = urlsplit(src)
    kept = [item for item in parts.query.split("&") if not item.lower().startswith("api_key=")]
    return parts._replace(query="&".join(kept)).geturl()


def _pack_src_problem(src: str) -> str | None:
    """_valid_pack_src 的拒绝原因；None = 放行。

    只为 400 日志服务：真机症状是「点片播放失败」，服务端只有一句
    src must be a private-network http url，看不出是主机名解析不了、
    解析到了 loopback/TUN 地址、还是根本没带参数。"""
    try:
        parts = urlsplit(src)
    except ValueError:
        return "urlsplit failed"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "scheme/host missing"
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 80, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        return "resolve failed: " + str(parts.hostname) + " (" + str(exc) + ")"
    addresses = {info[4][0] for info in infos}
    if not addresses:
        return "no address: " + str(parts.hostname)
    if not all(_is_private_ipv4(addr) for addr in addresses):
        return "non-private: " + str(parts.hostname) + " -> " + ",".join(sorted(addresses))
    return None


def _valid_pack_src(src: str) -> bool:
    return _pack_src_problem(src) is None


def _pack_lock_for(item_id: str) -> threading.Lock:
    with _PACK_LOCKS_GUARD:
        lock = _PACK_LOCKS.get(item_id)
        if lock is None:
            lock = threading.Lock()
            _PACK_LOCKS[item_id] = lock
        return lock


def _playlist_extinf_sum(playlist: Path) -> float:
    """就地解析 media playlist 的 EXTINF 求和——不跑 ffprobe，读路径零成本。"""
    total = 0.0
    try:
        text = playlist.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0.0
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            try:
                total += float(line[len("#EXTINF:"):].split(",", 1)[0])
            except ValueError:
                continue
    return total


def _pack_poisoned(meta: dict, out_dir: Path) -> bool:
    """自称全片（marker seconds=0）但 playlist 明显短于源时长的毒包。

    2026-10-04 深夜事故产物：34 个 marker 写 seconds=0.0、实际只有 2~4 段
    （约 24s）+ ENDLIST。_cache_fresh 对它永久命中、_maybe_renew_pack 见
    seconds==0 直接跳过，电视点片只能放 24 秒且永不自愈。判据：写 marker 时
    记下的源时长 plen，EXTINF 和 < plen*0.6 即毒；老 marker 没有 plen 时
    （旧代码产物）用绝对下限兜底——真全片不可能短于 2 分钟。
    """
    if meta.get("seconds") != 0:
        return False
    playlist = out_dir / "video.m3u8"
    if not playlist.exists():
        return False
    extinf_sum = _playlist_extinf_sum(playlist)
    plen = meta.get("plen") or 0.0
    if plen > 0:
        return extinf_sum < float(plen) * 0.6
    return extinf_sum < 120.0


def _write_marker(out_dir: Path, meta: dict) -> None:
    """原子写 source.json：tmp + os.replace。旧代码直写，ffmpeg 还在跑时
    被读了一半的 JSON 会让 _cache_fresh 把整个包判失效、反复重打。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / ".source.json.tmp"
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    os.replace(tmp, out_dir / "source.json")


def _src_duration_seconds(src: str) -> float:
    """源时长（秒）；探测失败回 0.0。只在写 seconds=0 marker 的后台路径调用，
    不碰 /jf/pack 热路径。"""
    try:
        from .relay import ffmpeg_visible_source
        from .probe import ffprobe_json, parse_probe_json

        fetch = ffmpeg_visible_source(src)
        info = parse_probe_json(ffprobe_json(fetch), Path(src))
        return info.duration or 0.0
    except Exception:
        return 0.0


def _rename_swap(src: Path, dst: Path) -> None:
    """原子交换两个目录（macOS renamex_np RENAME_SWAP）。

    换装期间 /_jf/<id>/video.m3u8 这条路径永远有内容（旧或新 inode），
    AVPlayer 每 ~13s 的 playlist 重载不会撞见 404——两步 rename 中间那条
    「目录消失一瞬」的缝，实测就是中场播放失败。
    """
    if os.name != "darwin":
        # Windows 没有 renamex_np：ctypes.CDLL(None).renamex_np 直接
        # AttributeError，而调用方只捕 OSError。主动抛 ENOSYS 让它落进
        # 已有的两步回落（rename→._trash_*、rename tmp→dst），语义与
        # macOS 上 swap 失败时一致：路径不断流，中间脏目录由 sweep 收。
        raise OSError(
            errno.ENOSYS,
            "renamex_np is darwin-only; caller falls back to two-step rename",
        )
    libc = ctypes.CDLL(None)
    func = libc.renamex_np
    func.restype = ctypes.c_int
    func.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    rc = func(
        os.fsencode(str(src)), os.fsencode(str(dst)), 0x00000002  # RENAME_SWAP
    )
    if rc != 0:
        raise OSError(ctypes.get_errno(), f"renamex_np swap failed: {src} -> {dst}")


_SWAP_TMP_PREFIXES = ("._upgrade_", "._trash_")
_SWAP_STALE_SECONDS = 45 * 60


def _pid_alive(pid: int) -> bool:
    """pid 是否还活着。查无此进程=False；权限不够等拿不准的一律算活。"""
    if os.name == "nt":
        return _pid_alive_nt(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _pid_alive_nt(pid: int) -> bool:
    """Windows 版：OpenProcess 查询，拿不到句柄再看错误码。

    os.kill(pid, 0) 在 Windows 上对死进程抛裸 OSError（WinError 87，不是
    ProcessLookupError）→ 被「拿不准算活」分支吞 → 死 pid 的回收目录白等
    45 分钟 mtime 闸。ERROR_ACCESS_DENIED(5)=进程存在但打不开（算活）；
    其余（87 ERROR_INVALID_PARAMETER 等）=查无此进程。
    """
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED


def _sweep_stale_swaps(parent: Path) -> int:
    """清死进程留下的 ._upgrade_*/._trash_* 临时目录，返回清掉几个。

    pid 后缀是跨进程并发的保险，但也丢了旧固定名的自愈——固定名下次重跑
    会被 rmtree 顶掉，带 pid 的不会，中断一多就堆垃圾。按 pid 活性补回
    自愈：只碰后缀 pid 已死的；v48 前的老固定名（无 pid 后缀）判不出
    活性，不碰，留给人工。
    """
    swept = 0
    now = time.time()
    for prefix in _SWAP_TMP_PREFIXES:
        for path in parent.glob(prefix + "*"):
            pid_text = path.name[len(prefix):].rsplit("_", 1)[-1]
            if not pid_text.isdigit():
                # v48 前的老固定名（无 pid 后缀）判不出活性，不碰，留给人工。
                continue
            if _pid_alive(int(pid_text)):
                # pid 还活 != 里面还有打包在跑：换装成功后 tmp 装着被替下的
                # 旧包，主进程不删就永久残留。按 mtime 补第二道闸（全片打包
                # 约 10 分钟，45 分钟阈值留足余量）。
                try:
                    if now - path.stat().st_mtime < _SWAP_STALE_SECONDS:
                        continue
                except OSError:
                    continue
            robust_rmtree(path)
            swept += 1
    return swept


_GROW_POLL_SECONDS = 1.5
_GROW_INIT_TIMEOUT = 120.0


#: 开区间 Range（`bytes=X-`）单次响应最多发这么多字节。
#:
#: 为什么（2026-11-08 真机实测）：AVPlayer 的 resource loader 要的是「从 X
#: 到结尾」，但它每次只消费 0.6~2MB 就把连接关掉。服务端若照单全收发
#: 8~24MB，多出来的字节占满消费者的 TCP 接收窗口后被整体丢弃——实测
#: video26.m4s 服务端发了 40.6MB、消费者前进了 8.77MB，**4.6 倍空转**。
#: 而那条链路的真实吞吐只有 4.8~6.5 Mbps（Mac Wi-Fi 2.4GHz），空转直接
#: 把可用的内容吞吐吃到 1/5，真机症状就是「一直卡住/转圈」。
#:
#: 截成有界区间后，消费者拿满一段再要下一段，链路利用率回到接近 1:1。
#: Content-Range 如实描述本段真正发了多少（`bytes X-Y/总长`），客户端据此
#: 续要剩余部分——这一行为已被真机验证：截断前它就一直在用「 advancing
#: offset + 开区间」逐段往前要。
#:
#: 0 = 不截（恢复旧的照单全收）。
MAX_OPEN_RANGE_SEND = int(os.environ.get(
    "DVPACK_MAX_OPEN_RANGE_SEND", 2 * 1024 * 1024))

#: 自适应窗口：按实测链路速率缩放单次开区间响应的字节数。
#:
#: 2MiB 在千兆内网是保守值，在 5 Mbps 的 2.4GHz Wi-Fi 上却是 3.2 秒的空口
#: 时间。写死的上限对两头都不合适，所以拿「上一段被消费者真实吃掉的速率」
#: 乘一个目标时长。拿不到样本（刚起服、刚被清过）时回落到静态上限。
ADAPTIVE_RANGE = os.environ.get(
    "DVPACK_ADAPTIVE_RANGE", "1").strip().lower() not in ("0", "false", "off", "no")
#: 一次响应大致覆盖多少秒的内容。太小会把请求切得过碎（每个请求都有
#: 建连/头开销），太大则退化成空转。1.5 秒在 5 Mbps 上约等于 0.9 MiB。
RANGE_TARGET_SECONDS = float(os.environ.get(
    "DVPACK_RANGE_TARGET_SECONDS", "1.5"))

_CLIENT_SPEEDS = SpeedRegistry()


def _sealed_prefix(tmp: Path) -> tuple[list[tuple[float, str]], int]:
    """全片临时目录里「已封段」的前缀，返回 (entries, sealed_count)。

    ffmpeg 的 hls muxer 边编码边写：先落 videoN.m4s，再把 videoN 追加进
    video.m3u8，然后才开写 videoN+1。所以磁盘上存在 videoN+1.m4s 就说明
    videoN.m4s 已经写完；列表里最后那一项对应的分片往往还在写。取
    「分片文件数 - 1」与「列表项数」的较小值，就是可以安全发布的前缀。
    """
    playlist = tmp / "video.m3u8"
    try:
        text = playlist.read_text(encoding="utf-8")
    except OSError:
        return [], 0
    entries = _playlist_entries(text)
    files = sorted(tmp.glob("video*.m4s"))
    sealed = min(len(entries), max(0, len(files) - 1))
    return entries[:sealed], sealed


def _published_count(out_dir: Path, name: str = "video.m3u8") -> int:
    """在播列表当前有几段——并段的发布下限，绝不能被砍短。

    ffmpeg 刚开写全片包时，tmp 里可能只有 1~2 段；而对齐后的 stub 已经有
    3 段。若以 0 起算，第一次并段就会把 3 段的在播列表覆盖成 2 段——播放器
    可能正握着第 3 段，列表一短它就断（2026-11-07 真机采样 3→2→4 复现）。
    """
    try:
        text = (out_dir / name).read_text(encoding="utf-8")
    except OSError:
        return 0
    return len(_playlist_entries(text))


def _init_mergeable(a: Path, b: Path) -> tuple[bool, str]:
    """并段安全闸：两份 init 段是否同一套可解码流。返回 (结论, 不兼容原因)。

    逐字节相同是充分条件、不是必要条件：ffmpeg movenc 在流中 extradata 变化时
    会追加第二个 dvh1 entry，hvcC 的数组 completeness 标志与多出来的前缀
    SEI(39) 数组也跟着变——2026-11-08 真机采样（de741a）20s stub 与全片包的
    init 只差这些，VPS/SPS/PPS、dvcC、colr、音轨逐字节全同、前两个分片也逐
    字节相同。按字节判会把这种包整体放弃并段，电视停在 20 秒处转圈（真机症状
    「播放卡住」）。判据本身在 bmff.init_stream_compatible。
    """
    try:
        left, right = a.read_bytes(), b.read_bytes()
    except OSError as exc:
        return False, f"读不到 init（{exc}）"
    return init_stream_compatible(left, right)


def _copy_atomic(src: Path, dst: Path) -> None:
    """复制并原子落位：先写同目录临时文件再 os.replace。

    AVPlayer 随时可能正在读 dst；原地覆盖会让它读到半截分片而报错。
    """
    tmp = dst.parent / (dst.name + ".growing")
    with src.open("rb") as fi, tmp.open("wb") as fo:
        while True:
            chunk = fi.read(1 << 20)
            if not chunk:
                break
            fo.write(chunk)
    os.replace(tmp, dst)


def _grow_playback(tmp: Path, out_dir: Path, stop: "threading.Event",
                   item_id: str) -> None:
    """全片打包期间把已封段并进在播包，让播放不中断。

    为什么（2026-11-07）：秒开 stub 只有约 18 秒，全片打包要 4~13 分钟。
    开环（EVENT、无 ENDLIST）只解决「AVPlayer 肯继续轮询」，解决不了
    「这十几分钟里放什么」——不并段的话电视就停在 18 秒处一直转圈，
    用户看到的就是「片子只能放 20 秒」。

    这里按 _sealed_prefix 的口径，把全片包里已写完的分片逐个复制进在播
    目录，并把 EVENT 列表一起改长。接缝长度为零的前提是 stub 已经
    _trim_stub_tail 砍掉截断尾段——那样 stub 就是全片包的严格前缀，
    播完最后一段的位置正好是全片包下一段的起点。

    发布量单调不减：起点是在播列表已有的段数。全片包刚开写时 tmp 里可能
    只有 1~2 段，若以 0 起算，第一次并段就会把 3 段的在播列表覆盖成 2 段，
    播放器可能正握着第 3 段，列表一短它就断。

    安全闸：只有两份 init.mp4 描述同一套可解码流（同一套参数集、同一套
    dvcC、同一套色彩/音轨信令）时才并段。不同就整体退化成「等换装」，
    绝不把解不动的分片喂给电视。判据见 _init_mergeable——逐字节相同是
    充分条件，但不是必要条件。
    """
    deadline = time.monotonic() + _GROW_INIT_TIMEOUT
    init_ok = False
    # 发布量只能单调不减：起点是在播列表已有的段数（对齐后的 stub 通常 3 段），
    # 不是 0。全片包刚开写时 tmp 里可能只有 2 段，以 0 起算会把在播列表砍短。
    published = _published_count(out_dir)
    while not stop.is_set():
        if not init_ok:
            if (tmp / "init.mp4").exists() and (out_dir / "init.mp4").exists():
                init_ok, reason = _init_mergeable(
                    tmp / "init.mp4", out_dir / "init.mp4")
                if not init_ok:
                    print(f"[serve] init 不兼容（{reason}），放弃并段 {item_id}",
                          flush=True)
                    return
            elif time.monotonic() > deadline:
                return
            else:
                time.sleep(_GROW_POLL_SECONDS)
                continue
        entries, sealed = _sealed_prefix(tmp)
        # max 兜住「全片包前缀比在播列表还短」的时序：那种时刻什么都不该发。
        # min(published, len(entries)) 防止 published 超出全片列表长度时越界。
        publish = max(sealed, min(published, len(entries)))
        if publish <= published:
            if stop.wait(_GROW_POLL_SECONDS):
                return
            continue
        try:
            for _extinf, uri in entries[published:publish]:
                seg = tmp / uri
                if seg.is_file():
                    _copy_atomic(seg, out_dir / uri)
            _write_growing_playlist(out_dir, entries[:publish])
        except OSError:
            if stop.wait(_GROW_POLL_SECONDS):
                return
            continue
        published = publish
        print(f"[serve] 并段 {item_id} → {published} 段", flush=True)


def _pack_full_swap(src: str, out_dir: Path, maps, texts, item_id: str,
                    name: str = "") -> None:
    """全片打进兄弟临时目录，marker 落定后整体换装。

    绝不在播 stub 上原地重写：ffmpeg hls muxer 开写即把 video.m3u8 截断成
    1 段，AVPlayer 正读着它 → 中场播放失败（2026-10-04 交接定案）。
    """
    # 临时目录名带 pid：prewarm CLI 与 serve 守护进程是两个进程，_pack_lock_for
    # 只是进程内 threading.Lock 互锁不到。同 item 并发打包若撞固定名临时
    # 目录会互 rmtree 对方在飞的目录——毒包事故同款机理的跨进程版。
    parent = out_dir.parent
    _sweep_stale_swaps(parent)
    tmp = parent / f"._upgrade_{item_id}_{os.getpid()}"
    if tmp.exists():
        robust_rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        # 打包期间就把已封段并进在播包：否则全片这 4~13 分钟里电视只有
        # 约 18 秒可看，停在原地转圈——「片子只能放 20 秒」的另一半成因。
        stop = threading.Event()
        grower = None
        # 并段只对单进程 pack_source 成立：parpack 的分块列表是 VOD 口径，
        # 要等 ffmpeg 退出才落盘，grower 全程读不到已封段。并行本来就默认关着
        # （audio tfdt 接缝偏移未修，见 _parallel_full），这里一并说清代价。
        if (os.environ.get("DVPACK_PARALLEL") != "1"
                and out_dir.is_dir() and (out_dir / "video.m3u8").is_file()
                and _is_stub_pack(out_dir)):
            # 在播的秒开 stub 先对齐成严格前缀并开环：AVPlayer 才会在打包期间
            # 持续轮询、拿到并进来的新段接着放，而不是播完 20 秒就停。
            # 放在起 grower 之前：stub 不开环，并进来的段也没有读者。
            _align_stub_to_full_pack(out_dir)
            grower = threading.Thread(
                target=_grow_playback,
                args=(tmp, out_dir, stop, item_id),
                daemon=True,
                name=f"dvpack-grow-{item_id}",
            )
            grower.start()
        try:
            if not _parallel_full(src, tmp, maps, texts):
                pack_source(
                    src,
                    tmp,
                    seconds=0.0,
                    maps=maps,
                    master_uri=f"/_jf/{item_id}/video.m3u8",
                    subtitle_texts=texts,
                    # EVENT 口径打全片：ffmpeg 才会边编码边写 video.m3u8，
                    # grower 才读得到已封段。换装前由 _seal_full_playlist
                    # 收回 VOD + ENDLIST。
                    playlist_type="event",
                )
        finally:
            # 并段线程必须在换装前停稳：它写的是 out_dir，换装要整目录替换。
            stop.set()
            if grower is not None:
                grower.join(timeout=10.0)
        # EVENT 是「还会有更多分片」的声明，不能当终态交给电视：换装前收回
        # VOD + ENDLIST。只改列表头，分片一个字节都不碰。
        _seal_full_playlist(tmp)
        marker = {
            "src": _src_fingerprint(src),
            "seconds": 0.0,
            "plen": _src_duration_seconds(src),
        }
        if name:
            # 片名进 marker：续跑 worker（/_jf/<id>/video.m3u8 触发）拿不到请求
            # 参数里的 name，在线字幕腿会退回「缺片名」而补不上英文。
            marker["name"] = name
        _write_marker(tmp, marker)
        if out_dir.exists():
            try:
                _rename_swap(tmp, out_dir)
            except OSError:
                # renamex_np 不可用时的两步回落：旧目录先挪去回收位再换上新
                # 目录，中途那一瞬路径缺失由 _respond 的 404 兜底（tvOS 侧
                # 该次重载失败，下一次重载即恢复）。
                trash = out_dir.parent / f"._trash_{item_id}_{os.getpid()}"
                if trash.exists():
                    robust_rmtree(trash)
                os.rename(out_dir, trash)
                try:
                    os.rename(tmp, out_dir)
                except OSError:
                    if not out_dir.exists():
                        os.rename(trash, out_dir)
                    raise
                robust_rmtree(trash)
            # renamex_np 是「交换」不是「移动」：成功后 tmp 路径下装的是被
            # 替下去的旧包。不删就永远烂在 _jf/._upgrade_* 里（2026-10-18
            # 现场 9 个残根全是它），pid 不死 sweep 也清不动。
            robust_rmtree(tmp)
        else:
            os.rename(tmp, out_dir)
    except BaseException:
        # BaseException 而非常规 Exception：Ctrl-C 来的 KeyboardInterrupt
        # 也要清掉自己的 tmp，否则死 pid 残骸只能等下一轮打包时清扫。
        robust_rmtree(tmp)
        raise


# 海报抽帧（2026-10-04 海报优化）：Jellyfin 侧完全无图的条目由 serve 从片源
# 抽一帧顶上。与打包同一条约束——出站读 Jellyfin 必须走回环中继（TCC）。
_POSTER_SEM = threading.BoundedSemaphore(2)
_POSTER_INFLIGHT: set[str] = set()
_POSTER_GUARD = threading.Lock()
_POSTER_BAD: dict[str, float] = {}
_POSTER_BAD_TTL = 900.0
_IMG_FETCH_SEM = threading.BoundedSemaphore(4)
_IMG_FETCH_TIMEOUT = 30.0


def _fetch_img(url: str) -> tuple[int, bytes]:
    """GET 一张上游图，返回 (状态码, 正文)；HTTPError 也走返回值不抛。

    走 ffmpeg_visible_source 换出来的可达地址：macOS 上 serve 进程读局域网
    要经回环中继（TCC，与打包/抽帧同一套道理），Windows 直连。404 由调用方
    原样透传（= Jellyfin 侧没有 Primary 图，客户端该回落 /jf/poster），其余
    状态码交调用方判 502。
    """
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from .relay import ffmpeg_visible_source

    req = Request(ffmpeg_visible_source(url), headers={"Accept": "image/*"})
    try:
        with urlopen(req, timeout=_IMG_FETCH_TIMEOUT) as resp:
            return resp.status, resp.read()
    except HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return exc.code, body


def _reattach_src_token(src: str, query: dict) -> str:
    """src 里缺 api_key 而请求顶层有时，把它补回 src 自己的查询串。

    两种客户端写法都要放行：规范做法是把 src 百分号编码后当参数值，此时
    api_key 安安稳稳躺在 src 的查询串里；而 dvplay 这类直接把 JF 全 URL
    插值进查询串的写法，src 自带的 & 会被 parse_qs 切成顶层参数，api_key
    就漏到了外面。漏了它 /jf/img 就取不到图（401），而客户端只会看到一面
    没有海报的墙。
    """
    if not src:
        return src
    from urllib.parse import quote, urlencode

    parts = urlsplit(src)
    if parse_qs(parts.query, keep_blank_values=True).get("api_key"):
        return src
    token = (query.get("api_key") or [""])[0]
    if not token:
        return src
    sep = "&" if parts.query else ""
    # 不用「src + 'api_key=' + token」的字面拼接：token 是请求侧运行时输入，
    # urlencode 走标准转义，避免凭据名+拼接的形状。
    return src + sep + urlencode({"api_key": token})


def _poster_bad_recent(item_id: str) -> bool:
    """该 item 的片源最近已知抽不出帧（磁盘全零之类）。

    只用 TTL 软缓存：到期后允许再试一次，这样用户在 Jellyfin 重下/重导
    文件后不用重启 serve 也能拿到真海报。
    """
    with _POSTER_GUARD:
        failed_at = _POSTER_BAD.get(item_id)
        if failed_at is None:
            return False
        if time.monotonic() - failed_at >= _POSTER_BAD_TTL:
            _POSTER_BAD.pop(item_id, None)
            return False
        return True


def _grab_poster_frame(fetch: str, ts: float, tmp: Path) -> tuple[str | None, dict[str, float]]:
    """seek 到 ts 抽一帧 600x900 落 tmp，并用 signalstats 量这一帧的画质。

    返回 (失败原因, signalstats 统计值)，失败原因为 None 即成功。抽帧与量
    测一趟完成：filter 链 signalstats,metadata=print 把统计值写进 stderr，
    parse_signalstats 只认带 lavfi.signalstats. 前缀的行，banner 与 frame=
    进度行一概不进评分。loglevel 必须是 info——metadata=print 打的就是
    info 级，压成 error 会把统计行连帧一起吞掉。
    """
    argv = [
        str(require(FFMPEG)),
        "-hide_banner",
        "-loglevel",
        "info",
        "-y",
        "-ss",
        f"{ts:.3f}",
        "-i",
        fetch,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-vf",
        # 600x900：兜底图是从帧里裁出来的方图，与 /jf/img 传 h=900 时的
        # 代理图同一把尺——墙要统一 2:3 卡片时两种来源才是同一个清晰度档
        # （/jf/img 默认不裁，见 poster 模块 docstring 的实测对比）。
        "signalstats,metadata=print,"
        "scale=600:900:force_original_aspect_ratio=increase,crop=600:900",
        # 片源是 limited-range（tv range）YUV 时 mjpeg 编码器直接拒收：
        # 「Non full-range YUV is non-standard」rc=-22。显式翻成 full-range
        # yuvj420p，海报才落得下来（2026-10-04 纽伦堡/Sean.Combs 现场）。
        "-pix_fmt",
        "yuvj420p",
        "-q:v",
        "4",
        "-f",
        "image2",
        str(tmp),
    ]
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0 or not tmp.exists():
        detail = (proc.stderr or "").strip().splitlines()
        return (detail[-1][:160] if detail else f"rc={proc.returncode}"), {}
    return None, parse_signalstats(proc.stderr or "")


def _make_poster(src: str, dest: Path) -> None:
    """从片源抽一帧当海报：按片长给多点位候选，signalstats 评分选最优帧。

    老代码只抽 12%（35% 兜底）且判据是「JPEG >= 4000B 就算不黑」——台标帧
    有字形，体积照样过线，墙上顶着一张死板的台标图。现在按 poster.
    frame_candidates 给 5 个候选点，逐帧用 signalstats 量 YAVG/YMIN/YMAX/
    SATAVG 评分（poster.frame_score）：死黑、死白、纯平帧出局，中间调 +
    动态范围 + 彩度高的帧胜出。够好（>= GOOD_ENOUGH）即提前收工——通常
    第一个候选点就命中，不比老代码多花一趟 seek。统计值量不到时退回老体积
    判据；最后一候选无条件保底（iw3 那种每帧全同的短片没有"更好的一帧"，
    有图总比抽不出来强，与老代码一致）。
    """
    from .relay import ffmpeg_visible_source
    from .probe import ffprobe_json, parse_probe_json

    fetch = ffmpeg_visible_source(src)
    try:
        info = parse_probe_json(ffprobe_json(fetch), Path(src))
        duration = info.duration or 0.0
    except Exception:
        duration = 0.0
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / (dest.name + ".tmp")
    best = dest.parent / (dest.name + ".best")
    candidates = frame_candidates(duration)
    best_score: float | None = None
    last_error = ""
    for ts in candidates:
        is_last = ts == candidates[-1]
        error, stats = _grab_poster_frame(fetch, ts, tmp)
        if error:
            last_error = error
            tmp.unlink(missing_ok=True)
            continue
        if stats and {"YAVG", "YMIN", "YMAX"} <= stats.keys():
            score = frame_score(stats)
        elif tmp.stat().st_size >= 4000:
            # 统计值量不到（filter 被裁/上游只有音频流）：退回老体积判据，
            # 给中等分继续找更好的，不当场收。
            score = 50.0
        else:
            score = -1.0
        if is_last and score < 0.0:
            score = 0.0
        if score >= 0.0 and (best_score is None or score > best_score):
            best.unlink(missing_ok=True)
            os.replace(tmp, best)
            best_score = score
        else:
            tmp.unlink(missing_ok=True)
        if best_score is not None and best_score >= GOOD_ENOUGH:
            break
    if best_score is not None:
        os.replace(best, dest)
        return
    raise RuntimeError(f"海报抽帧失败：{last_error or '未知错误'}")


def _cache_fresh(out_dir: Path, src: str, seconds: float) -> bool:
    marker = out_dir / "source.json"
    if not (out_dir / "master.m3u8").exists() or not marker.exists():
        return False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if _pack_poisoned(meta, out_dir):
        return False
    return meta.get("src") == _src_fingerprint(src) and meta.get("seconds") == seconds


def _playlist_entries(text: str) -> list[tuple[float, str]]:
    """解析 media playlist 的 (EXTINF, URI) 序列，忽略所有 # 注释行。"""
    entries: list[tuple[float, str]] = []
    pending = None
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            try:
                pending = float(line[len("#EXTINF:"):].split(",", 1)[0])
            except ValueError:
                pending = None
            continue
        if not line or line.startswith("#"):
            continue
        if pending is not None:
            entries.append((pending, line))
            pending = None
    return entries


def _write_growing_playlist(out_dir: Path, entries: list[tuple[float, str]],
                            name: str = "video.m3u8") -> None:
    """原子写一份「还能长」的 EVENT media playlist（无 ENDLIST）。

    VOD + ENDLIST 是「这份列表到此为止」的强声明，AVPlayer 拿到就不再轮询；
    EVENT 才是「后续会追加」的口径。只改列表头，EXTINF/URI 逐行照抄，
    不碰任何分片字节。
    """
    header = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS",
              "#EXT-X-TARGETDURATION:%d" % max(1, math.ceil(max(e for e, _ in entries))),
              "#EXT-X-MEDIA-SEQUENCE:0",
              "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-MAP:URI=\"init.mp4\""]
    body: list[str] = []
    for extinf, uri in entries:
        body.append(f"#EXTINF:{extinf:.6f},")
        body.append(uri)
    tmp = out_dir / (name + ".open")
    tmp.write_text("\n".join(header + body) + "\n", encoding="utf-8")
    os.replace(tmp, out_dir / name)


def _seal_full_playlist(out_dir: Path, name: str = "video.m3u8") -> int:
    """把 EVENT 列表收成 VOD + ENDLIST，返回段数（本就不是 EVENT 就原样返回）。

    为什么（2026-11-07）：全片包必须用 EVENT 口径打，grower 才读得到「已经
    封了哪些段」——VOD + hls_list_size 0 时 ffmpeg 直到进程退出才写
    video.m3u8，并段线程全程空转，续播退化回「只能放 20 秒」。

    但 EVENT 无 ENDLIST 是「还会有更多分片」的声明，不能当成终态交给电视：
    换装前必须在这里收回 VOD + ENDLIST，播放器才会正常宣告播完。
    只改列表头，EXTINF/URI 逐行照抄，分片一个字节都不碰。
    """
    playlist = out_dir / name
    try:
        text = playlist.read_text(encoding="utf-8")
    except OSError:
        return 0
    entries = _playlist_entries(text)
    if not entries:
        return 0
    if "#EXT-X-ENDLIST" in text and "PLAYLIST-TYPE:EVENT" not in text:
        return len(entries)
    header = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS",
              "#EXT-X-TARGETDURATION:%d" % max(1, math.ceil(max(e for e, _ in entries))),
              "#EXT-X-MEDIA-SEQUENCE:0",
              "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MAP:URI=\"init.mp4\""]
    body: list[str] = []
    for extinf, uri in entries:
        body.append(f"#EXTINF:{extinf:.6f},")
        body.append(uri)
    tmp = out_dir / (name + ".sealed")
    tmp.write_text("\n".join(header + body + ["#EXT-X-ENDLIST"]) + "\n", encoding="utf-8")
    os.replace(tmp, playlist)
    return len(entries)


def _trim_stub_tail(out_dir: Path, name: str = "video.m3u8") -> int:
    """砍掉秒开 stub 的尾段，返回剩下的段数。

    为什么（2026-11-07）：stub 是 `-t INSTANT_PACK_SECONDS` 打出来的，最后
    一段必然被时长截断（实测 20s 源打出 6.0/6.0/6.0/2.173 四段）。全片包
    没有这道截断，它的尾段是完整的一段。两边同一索引的段时长不同，
    后台把全片段并进来时就会在接缝处跳走几秒——实测 20.17s 直接跳到 24s。

    把截断的尾段从列表里摘掉（分片文件留着，全片包同名覆盖即可），stub 就
    成了全片包的严格前缀：播完最后一段的位置，正好是全片包下一段的起点，
    接缝长度为零。代价是秒开内容少一段（约 6 秒），换来续播不跳帧。
    """
    playlist = out_dir / name
    try:
        text = playlist.read_text(encoding="utf-8")
    except OSError:
        return 0
    entries = _playlist_entries(text)
    if len(entries) < 2:
        return len(entries)
    kept = entries[:-1]
    try:
        _write_growing_playlist(out_dir, kept, name)
    except OSError:
        return len(entries)
    return len(kept)


def _open_stub_playlist(out_dir: Path, name: str = "video.m3u8") -> bool:
    """把 VOD 收尾的 stub 列表开环成 EVENT 口径，返回是否真的改过。

    为什么（2026-11-07）：秒开 stub 只有 20 秒 / 4 段，全片后台换装要 4~13
    分钟。带 `#EXT-X-ENDLIST` 的 `#EXT-X-PLAYLIST-TYPE:VOD` 列表等于同时
    告诉 AVPlayer「这份列表不会变」且「没有更多分片了」——电视播完这 4 段
    就停，或由客户端拿同一份列表重头循环，真机症状「片子只能放 20 秒」。

    只剥 ENDLIST 不够：RFC 8216 里 VOD 的语义就是「播放列表不会改变」，
    播放器有权据此停止轮询。必须一并把 VOD 翻成 EVENT，AVPlayer 才会按
    TARGETDURATION 持续轮询同一 URL；全片段并进来后的下一次轮询就拿到长
    列表，从当前进度无缝接着放，用户不必重看片头。

    全片包仍写 ENDLIST（pack_source 的 vod 口径不变），轮询到它即宣告完整。
    本函数幂等：已经开过环的列表再调一次原样返回 False。
    """
    playlist = out_dir / name
    try:
        text = playlist.read_text(encoding="utf-8")
    except OSError:
        return False
    if "#EXT-X-ENDLIST" not in text and "PLAYLIST-TYPE:VOD" not in text:
        return False
    entries = _playlist_entries(text)
    if not entries:
        return False
    try:
        _write_growing_playlist(out_dir, entries, name)
    except OSError:
        return False
    return True


def _read_marker(out_dir: Path) -> dict:
    """读 source.json；不存在或读坏了一律回空 dict（调用方按「不是全片」处理）。"""
    marker = out_dir / "source.json"
    if not marker.exists():
        return {}
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _open_stub_if_needed(out_dir: Path) -> bool:
    """磁盘上躺着的是秒开 stub（marker seconds 非 0）就把它开环。

     fresh 打包路径之外的所有入口都靠它兜底：重开同一部片、上一会话留下的
     stub、_maybe_renew_pack 换装前的那份。不开环的话 AVPlayer 拿到的还是
     VOD+ENDLIST，照样停在 20 秒处——真机症状复现，而服务端日志一片安静。
    自称全片（seconds==0）或毒包都不碰：前者已经带 ENDLIST 是正确终态，
     后者要走 _maybe_renew_pack 的自愈重打。
    """
    if not _is_stub_pack(out_dir):
        return False
    return _open_stub_playlist(out_dir)


def _is_stub_pack(out_dir: Path) -> bool:
    """盘上这份是不是「秒开 stub」：marker 在、seconds 非 0、不是毒包。

    自称全片（seconds==0）不算：它带 ENDLIST 是正确终态，轮询到即宣告完整，
    开环反而会让 AVPlayer 永无止境地轮询一份已经放完的列表。毒包也不算：
    要走 _maybe_renew_pack 的自愈重打，开环只会让坏包播得更久。
    """
    meta = _read_marker(out_dir)
    if not meta or meta.get("seconds") in (0, 0.0, None):
        return False
    return not _pack_poisoned(meta, out_dir)


def _align_stub_to_full_pack(out_dir: Path, name: str = "video.m3u8") -> int:
    """把秒开 stub 整理成「全片包的严格前缀 + 开环 EVENT」，返回保留段数。

    为什么（2026-11-07）：真机症状「片子只能放 20 秒」由两半拼成——
    AVPlayer 播完 stub 那 4 段就停（列表带 ENDLIST 的 VOD 口径），以及全片
    打包那几分钟里没有任何新内容可放（开环了也没段可并）。两半一起治：

    1. _trim_stub_tail：stub 由 `-t INSTANT_PACK_SECONDS` 打出，末段必然被
       时长截断（20s 源 → 6/6/6/2.173 四段），全片包同索引是完整的一段。
       两边同一索引段时长不同，后台把全片段并进来时播放器会在接缝处跳走
       几秒（实测 20.17s 直接跳到 24s）。砍掉截断尾段，stub 就成了全片包的
       严格前缀，接缝长度为零。
    2. _open_stub_playlist：VOD+ENDLIST 等于同时声明「列表不会变」和「没有
       更多分片」，播放器有权据此停止轮询。翻成 EVENT 它才会按 TARGETDURATION
       持续轮询同一 URL，全片段并进来后的下一次轮询就接着放。

    与 remux.trim_stub_tail 不是一回事：那个按 min_seconds 丢「几帧的残尾」
    （治黑屏），这个无条件丢末段（治并段接缝），且只管 serve 的秒开 stub。

    幂等：已对齐又已开环的列表再调一次，返回原段数、一个字节都不改盘。
    判据用列表形态而不是计数器：ffmpeg 的 stub 永远是 VOD+ENDLIST，而
    _write_growing_playlist 的产出永远是 EVENT 且无 ENDLIST——「没开环」
    就等价于「没对齐过」。align 在 marker 落盘前跑（秒开路径），不能靠
    marker 记状态。
    """
    try:
        text = (out_dir / name).read_text(encoding="utf-8")
    except OSError:
        return 0
    entries = _playlist_entries(text)
    if not entries:
        return 0
    if "#EXT-X-ENDLIST" not in text and "PLAYLIST-TYPE:VOD" not in text:
        # 已经开环 = 已经对齐过。再砍一次会把一段完整内容砍掉——秒开路径和
        # _pack_full_swap 会各调一次本函数，漏了这条就不是幂等。
        return len(entries)
    kept = _trim_stub_tail(out_dir, name)
    if kept:
        _open_stub_playlist(out_dir, name)
    return kept


def _pack_playable(out_dir: Path, src: str) -> bool:
    """磁盘上是否已有一份能立刻起播的产物（秒开段也算，不要求全片）。

    判据只要 master.m3u8 + video.m3u8 在、source.json 的 src 指纹对得上：
    全片与否交给 _maybe_renew_pack / _spawn_full_pack 在后台补，
    请求线程一秒都不该花在 ffmpeg 上。

    2026-10-03 现场：旧实现在 _jf_pack 里只问 _cache_fresh(out_dir, src, seconds)，
    而秒开包的 marker 记的是 INSTANT_PACK_SECONDS，客户端要的是 0.0（全片），
    两个数永远不相等 → 每一次点击都重新现打，还要跟后台全片包抢
    _pack_lock_for；/jf/pack 阻塞几十秒到十几分钟，AVPlayer 等 302 超时
    直接抑连接，真机症状就是「点片没反应 / 播放失败」，serve 日志里留 BrokenPipeError。
    """
    marker = out_dir / "source.json"
    if not (out_dir / "master.m3u8").exists():
        return False
    if not (out_dir / "video.m3u8").exists():
        return False
    if not marker.exists():
        return False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if _pack_poisoned(meta, out_dir):
        return False
    return meta.get("src") == _src_fingerprint(src)


# 打包前的磁盘闸。一部 4K DV 片全片 5~15GB，_jf 产物按片缓存、旧代码从不淘汰，
# 连点几部就把盘吃到 100%（2026-10-03 现场：9 部 87GB，926GB 盘可用只剩 1.1GB）。
# 打满之后每个分片都 ENOSPC、playlist 被冲空、/jf/pack 回 502，电视侧只剩
# 「播放失败 / Cannot Open」，而真正的原因在 serve 日志里埋着。
# 24GB 而不是 12GB：单部 4K DV 全片包实测 4.4~7.7G、最坏 15G，且全局并发
# 2 路全片 + 秒开包同时写盘。闸小于单包最坏体积时，pack 放一半 ENOSPC、
# playlist 冲空——2026-10-18 现场（15G 可用仍连挂）就是这么来的。
# 可用环境变量 DVPACK_MIN_FREE_GB 覆盖（默认仍是 24GB）：
# 盘本来就紧张、只想打**秒开预览包**（体积小一个量级）时，把闸调低；
# 全片包仍建议留足 24GB，否则中途 ENOSPC。
def _min_free_bytes() -> int:
    raw = os.environ.get("DVPACK_MIN_FREE_GB", "").strip()
    if not raw:
        return 24 * 1024 ** 3
    try:
        gb = float(raw)
    except ValueError:
        return 24 * 1024 ** 3
    return max(1, int(gb * 1024 ** 3))


MIN_FREE_BYTES = _min_free_bytes()


def _free_bytes(path: Path) -> float:
    # path 可能还不存在（首包时 _jf/<id> 尚未创建）：disk_usage 对不存在
    # 的路径抛 OSError，旧实现直接回 0.0，磁盘闸把每次首包都误判成「盘满
    # 507」（tests/test_jfpack.py 现场）。逐级上溯到最近的已存在目录再查。
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return float(shutil.disk_usage(probe).free)
    except OSError:
        return 0.0


def _dir_size_bytes(path: Path) -> float:
    try:
        return float(sum(f.stat().st_size for f in path.rglob("*") if f.is_file()))
    except OSError:
        return 0.0


def _jf_cache_entries(root: Path) -> list[tuple[Path, float]]:
    """_jf 缓存目录 + 最后使用时间（取 video/master 列表的 mtime）。"""
    cache = root / "_jf"
    if not cache.is_dir():
        return []
    entries: list[tuple[Path, float]] = []
    for child in cache.iterdir():
        if not child.is_dir():
            continue
        # ._upgrade_* / ._trash_* 是换装临时目录，不是缓存条目：它们没有
        # master 列表（stamp=0）会被 LRU 当成最旧产物误杀，而里面正跑着
        # 几分钟的全片 ffmpeg。
        if child.name.startswith("."):
            continue
        stamp = 0.0
        for probe in ("video.m3u8", "master.m3u8"):
            try:
                stamp = max(stamp, (child / probe).stat().st_mtime)
            except OSError:
                continue
        entries.append((child, stamp))
    return entries


def _ensure_disk_room(root: Path, need_bytes: float, keep: Path | None = None) -> bool:
    """腾出 need_bytes 可用空间；不够就地按 LRU 淘汰最旧的 _jf 产物。

    返回 False 表示连淘汰都腾不出来，调用方必须拒绝打包而不是硬写——
    硬写的结局是把正在播放的 playlod 状态写坏，比明确报错更难查。
    """
    if _free_bytes(root) >= need_bytes:
        return True
    entries = sorted(
        (entry for entry in _jf_cache_entries(root) if keep is None or entry[0] != keep),
        key=lambda entry: entry[1],
    )
    for child, _stamp in entries:
        if _free_bytes(root) >= need_bytes:
            break
        size = _dir_size_bytes(child)
        print(f"[serve] 磁盘不足，淘汰旧缓存 {child.name}（约 {size / 2**30:.1f}GB）", flush=True)
        robust_rmtree(child)
    return _free_bytes(root) >= need_bytes


def _touch_active_pack(filesystem: str) -> None:
    """播放中的包给 video.m3u8 续命。

    LRU 按 video.m3u8 的 mtime 淘汰旧包，而播放过程只读分片、不改 mtime：
    看了一半的包时间戳停在开播那一刻，等新片打包触发 _ensure_disk_room 时，
    在播包会被当成「最旧」误杀 → 中场 404「播放失败」。每次 serve 视频段/
    playlist 时 touch 一下即防；开销一次 utime，可忽略。
    """
    try:
        path = Path(filesystem)
        parts = path.parts
        if "_jf" not in parts or not path.name.startswith("video"):
            return
        jf = parts.index("_jf")
        # 只认 .../_jf/<id>/video... 这一层，子目录（subs/ 等）不碰
        if jf + 2 != len(parts) - 1:
            return
        playlist = path.parent / "video.m3u8"
        if playlist.is_file():
            os.utime(playlist, None)
    except OSError:
        pass


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int  # 闭区间

    @property
    def length(self) -> int:
        return self.end - self.start + 1


def parse_range(value: str | None, length: int) -> tuple[str, ByteRange | None]:
    """把 Range 头算成 (结论, 区间)。

    多区间只回 `FULL`：RFC 9110 规定服务端不支持多区间时必须忽略 Range 发整个响应，
    回 416 会让客户端直接放弃这个资源。
    """
    if not value or length <= 0:
        return FULL, None
    unit, _, spec = value.partition("=")
    if unit.strip().lower() != "bytes" or not spec or "," in spec:
        return FULL, None
    first, _, last = spec.partition("-")
    try:
        if not first and not last:
            return FULL, None
        if not first:  # bytes=-N：末尾 N 字节
            size = int(last)
            if size <= 0:
                return FULL, None
            return PARTIAL, ByteRange(max(0, length - size), length - 1)
        start = int(first)
        end = int(last) if last else length - 1
    except ValueError:
        return FULL, None
    if start >= length or start > end:
        return UNSATISFIABLE, None
    return PARTIAL, ByteRange(start, min(end, length - 1))


def _open_ended_range(value: str | None) -> bool:
    """Range 是不是 `bytes=X-` 这种不带上界的开区间请求。

    与 `bytes=X-<last>`（有界）分开：有界区间是客户端点名要的确切字节，
    一个字节都不能少；开区间只是「从 X 起给我剩下的」，本端有权分段给。
    """
    if not value:
        return False
    _, _, spec = value.partition("=")
    first, _, last = spec.partition("-")
    return bool(first.strip()) and not last.strip()


class HlsRequestHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # AVPlayer 会复用连接，1.0 会让它反复重建
    # keep-alive 没设读超时：电视切台/退后台/换网卡后那条连接就缸在
    # ESTABLISHED/CLOSE_WAIT 没人收，一条会话漏一个 fd（ThreadingHTTPServer 还得配一个线程）。
    # 筍到几百个就 os.pipe() EMFILE（errno 24）：ffprobe 起不来、pack_source
    # 抛异常、/jf/pack 回 502，真机症状正是「播放失败」。
    # 设了超时，rfile.readline() 到点抛 TimeoutError，
    # BaseHTTPRequestHandler 自动 close_connection，线程随 socket 一起回收。
    timeout = 30

    def guess_type(self, path: str) -> str:
        return MIME_TYPES.get(Path(path).suffix.lower()) or super().guess_type(path)


    # 预热包续期：首包只打 WARM_PACK_SECONDS 秒（源可能是 106 分钟），电视播完
    # 这 3 分钟就带 ENDLIST 结束，用户看到的是「反复循环 / 只能看一小段」。
    # AVPlayer 对 VOD playlist 每 ~13s 重载一次 video.m3u8，正好当钩子：重载
    # 够多次就说明预热段被消费完了，此时用全片重打并原子替换。
    _RENEW_AFTER_LOADS = 6
    # 同一 item 在本进程内最多补几次全片。全片打包失败时 marker 停在预热口径，
    # 无上限就等于每 6 次列表重载再打一遍全片——实测把 926GB 盘吃到 100%，
    # 之后每个分片 ENOSPC、/jf/pack 502，电视侧只剩「播放失败」。
    _RENEW_MAX_TRIES = 3

    def _maybe_renew_pack(self) -> None:
        path = self.path.split("?")[0]
        m = re.match(r"^/_jf/([A-Za-z0-9_.-]+)/video\.m3u8$", path)
        if not m:
            return
        item_id = m.group(1)
        out_dir = Path(self.directory) / "_jf" / item_id
        marker = out_dir / "source.json"
        if not marker.exists():
            return
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        cached_seconds = meta.get("seconds")
        poisoned = _pack_poisoned(meta, out_dir)
        # 已经是全片（seconds==0）或未知口径就不动，避免反复重打；毒包例外：
        # 自称全片实则 24 秒，必须立刻重打自愈，不能等用户再点一次。
        if (cached_seconds == 0 or cached_seconds is None) and not poisoned:
            return
        if not poisoned:
            with _RENEW_GUARD:
                _RENEW_COUNT[item_id] = _RENEW_COUNT.get(item_id, 0) + 1
                loads = _RENEW_COUNT[item_id]
            if loads < self._RENEW_AFTER_LOADS:
                return
        with _RENEW_GUARD:
            tries = _RENEW_TRIES.get(item_id, 0)
            if tries >= self._RENEW_MAX_TRIES:
                return
            _RENEW_TRIES[item_id] = tries + 1
        if not _ensure_disk_room(out_dir.parent, MIN_FREE_BYTES, keep=out_dir):
            print(f"[serve] 磁盘不足，取消 {item_id} 全片续期", flush=True)
            return
        src = meta.get("src", "")
        if not (src.startswith("http://") or src.startswith("https://")):
            return
        # 指纹还原不出 api_key（故意不落盘），所以只能用当前 src 试；
        # Jellyfin 的 static 直连在会话存活期内不需要 api_key。
        # 全片换装分钟级：丢后台线程，绝不能占着电视的 playlist 重载请求
        # 同步跑（旧实现占着请求线程几分钟，重载超时即中场播放失败）。
        def worker() -> None:
            with _FULL_PACK_SEM:
                with _pack_lock_for(item_id):
                    # 双检：等锁/等信号量期间可能另一个线程刚换装完
                    try:
                        now = json.loads(marker.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        return
                    if now.get("seconds") == 0 and not _pack_poisoned(now, out_dir):
                        return
                    try:
                        resolution = _subtitle_texts(src, root=self.directory)
                        _pack_full_swap(src, out_dir, VIDEO_AUDIO_MAPS,
                                        resolution.texts, item_id,
                                        name=str(meta.get("name") or ""))
                        with _RENEW_GUARD:
                            _RENEW_COUNT[item_id] = 0
                        from . import subs

                        wanted = {lang for lang, *_ in subs.BILINGUAL_TRACKS}
                        if not wanted.issubset(set(resolution.texts or {})):
                            # 缺任一语言就补（单语片缺另一半也算）。
                            self._spawn_online_subs(
                                src, item_id, out_dir,
                                name=str(meta.get("name") or ""),
                            )
                    except Exception:
                        traceback.print_exc()

        threading.Thread(target=worker, daemon=True, name=f"dvpack-renew-{item_id}").start()

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == JFPACK_PATH:
            self._jf_pack()
            return
        if path == JFPOSTER_PATH:
            self._jf_poster()
            return
        if path == JFPROBE_PATH:
            self._jf_probe()
            return
        if path == JFSUBS_PATH:
            self._jf_subs()
            return
        if path == JFIMG_PATH:
            self._jf_img()
            return
        if path == JFPURGE_PATH:
            self._jf_purge()
            return
        if path == SPEED_PATH:
            self._speed_report()
            return
        self._maybe_renew_pack()
        self._respond(body=True)

    def do_HEAD(self) -> None:
        if self.client_address:
            _CLIENT_SPEEDS.forget(self.client_address[0])
        self._respond(body=False)

    def _cache_header(self) -> str:
        # 一律 no-store：重打包会换掉 init 段口径（2026-09-26 换 range 重打包，
        # ATV 握着 max-age=3600 的旧 init 就是「颜色不对 + 不亮」的复发现场）。
        # 局域网带宽不是瓶颈，缓存命中也换不来什么。
        return "no-store"

    def _respond(self, *, body: bool) -> None:
        filesystem = self.translate_path(self.path)
        if not os.path.isfile(filesystem):
            # 状态行的 reason phrase 必须是 latin-1，中文会让整个连接被掐断
            # （实测：send_error(404, "没有这个文件") 触发 UnicodeEncodeError，
            #  客户端看到的是 RemoteDisconnected）
            self.send_error(404, "no such file")
            return
        # 在播包续命：LRU 按 video.m3u8 mtime 淘汰，播放只读不改 mtime，
        # 不 touch 的话看了一半的包会被新打包的磁盘闸当中场误杀
        _touch_active_pack(filesystem)

        length = os.stat(filesystem).st_size
        verdict, rng = parse_range(self.headers.get("Range"), length)
        client_key = self.client_address[0] if self.client_address else "?"
        name = os.path.basename(filesystem)
        # 开区间请求分段给：见 MAX_OPEN_RANGE_SEND。有界区间（bytes=X-Y）
        # 是客户端点名要的确切字节，一律不截。
        raw_range = self.headers.get("Range")
        if rng is not None and MAX_OPEN_RANGE_SEND > 0 and _open_ended_range(raw_range):
            # 上一次响应之后是不是紧接着往前要：是就说明消费者已经吃完了
            # 那一段，间隔正好是链路的内容吞吐（见 dvpack/speed.py）。
            measured = _CLIENT_SPEEDS.poll_advance(client_key, name, rng.start)
            cap = MAX_OPEN_RANGE_SEND
            if ADAPTIVE_RANGE:
                cap = _CLIENT_SPEEDS.cap_bytes(
                    client_key,
                    target_seconds=RANGE_TARGET_SECONDS,
                    max_bytes=MAX_OPEN_RANGE_SEND,
                )
            capped_end = rng.start + cap - 1
            if capped_end < rng.end:
                hint = (f"{measured * 8 / 1e6:.1f} Mbps" if measured
                        else "尚无样本")
                print(f"[serve] 开区间截断 {name} "
                      f"{rng.start}-{rng.end} → {rng.start}-{capped_end}"
                      f"（{cap // 1024}KiB/次，{hint}）",
                      flush=True)
                rng = ByteRange(rng.start, capped_end)
        # 诊断：ATV 反复只要同一个分片时，必须看见它到底在要哪些字节、
        # 以及本端回了什么，否则「卡住」只能靠猜（2026-11-08 真机现场：
        # video12.m4s 被 206 循环打了 6 分钟，Range 头是关键缺失信息）。
        if rng is not None:
            print(f"[serve] range {name} "
                  f"{rng.start}-{rng.end}/{length} "
                  f"({rng.length}B, ua={self.headers.get('User-Agent', '?')[:40]})",
                  flush=True)
        if verdict == UNSATISFIABLE:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{length}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        start = rng.start if rng else 0
        size = rng.length if rng else length
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", self.guess_type(filesystem))
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", self._cache_header())
        if rng:
            self.send_header("Content-Range", f"bytes {rng.start}-{rng.end}/{length}")
        self.end_headers()
        if not body:
            return
        with open(filesystem, "rb") as handle:
            handle.seek(start)
            # 诊断：区分「服务端被 TCP 窗口堵住」（网络瓶颈）与「客户端读一点
            # 就关」（客户端主动少读）。前者 sent 耗时长，后者耗时可短可长但
            # 紧跟 ConnectionReset/BrokenPipe。
            _t0 = time.monotonic()
            sent = self._pipe(handle, size)
            elapsed = max(1e-9, time.monotonic() - _t0)
            # now=_t0：配对要从「开始写」算起，写入耗时里含内核缓冲，
            # 单看它会把慢链路算快一倍以上（见 dvpack/speed.py）。
            _CLIENT_SPEEDS.note_response(client_key, name, start, sent, now=_t0)
            print(f"[serve] sent {name} "
                  f"{sent}/{size}B in {elapsed:.2f}s "
                  f"({sent * 8 / elapsed / 1e6:.1f} Mbps, "
                  f"有效 {sent * 100 // max(1, size)}%)",
                  flush=True)

    def _pipe(self, handle, remaining: int, chunk: int = 256 * 1024) -> int:
        return stream_file(handle, self.wfile, remaining, chunk=chunk)

    def _speed_report(self) -> None:
        payload = json.dumps({
            "adaptive": ADAPTIVE_RANGE,
            "target_seconds": RANGE_TARGET_SECONDS,
            "max_bytes": MAX_OPEN_RANGE_SEND,
            "clients": _CLIENT_SPEEDS.snapshot(),
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _jf_pack(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        src = (query.get("src") or [""])[0]
        item_id = (query.get("id") or [""])[0]
        raw_seconds = (query.get("seconds") or ["0"])[0]  # 0 = full source duration
        # 客户端直传片名（App 有）：在线字幕腿要靠它检索公网字幕。
        item_name = (query.get("name") or [""])[0]
        # audio=0 → 视频-only 打包（drop 音轨）。tvOS 上 eac3 音轨与 video track
        # 的 mdhd timescale 不同步时 AVPlayer 会在某一片之后 stall，实测停在第 8 片
        # 附近并触发自动重播。留 audio=1（默认）保持音画完整。
        raw_audio = (query.get("audio") or ["1"])[0]
        if not _valid_pack_src(src):
            # 400 的真实原因必须落盘：否则真机「点片播放失败」只能看到一句
            # 地址不合规，无从判断是主机名、loopback 还是参数缺失。src 走
            # _src_fingerprint 脱敏（剥 api_key）。
            print(
                "[serve] /jf/pack 400 ("
                + (_pack_src_problem(src) or "unknown")
                + ") src="
                + _src_fingerprint(src),
                flush=True,
            )
            self.send_error(400, "src must be a private-network http url")
            return
        if not ID_PATTERN.match(item_id):
            self.send_error(400, "bad item id")
            return
        # 点号过得 ID_PATTERN，但纯点号 id（..、...）会把 out_dir 变成
        # <root>/_jf/.. ——即静态根目录本身，打包产物直接写进 serve 根
        if set(item_id) <= {"."}:
            self.send_error(400, "bad item id")
            return
        try:
            parsed_seconds = float(raw_seconds)
        except ValueError:
            self.send_error(400, "bad seconds")
            return
        # 0 = full source duration. hls_command omits -t for falsy seconds,
        # so the client gets the complete Jellyfin movie instead of a 60s preview.
        if parsed_seconds == 0:
            seconds = 0.0
        else:
            seconds = min(SECONDS_LIMITS[1], max(SECONDS_LIMITS[0], parsed_seconds))

        if raw_audio not in ("0", "1"):
            self.send_error(400, "bad audio")
            return
        maps = VIDEO_ONLY_MAPS if raw_audio == "0" else VIDEO_AUDIO_MAPS
        # m5=1：RPU M5 重排诊断模式（dovi_tool -m 5 inject-rpu）。
        # 专门用于真机 A/B 验证「single-fmp4 + M5 reshape 能不能点亮 DV 徽标」。
        # 产物写到 _jf/<id>_m5/，与主缓存隔离，不影响正常播放。
        raw_m5 = (query.get("m5") or ["0"])[0]
        if raw_m5 not in ("0", "1"):
            self.send_error(400, "bad m5")
            return
        rpu_m5 = raw_m5 == "1"

        out_name = item_id + ("_m5" if rpu_m5 else "")
        out_dir = Path(self.directory) / "_jf" / out_name
        # 无锁快路：产物已在盘上（秒开段或全片）秒回 302。这次读盘绝不能排在
        # _pack_lock_for 后面——后台全片 worker 持同一把非重入锁跑好几分钟，
        # 期间每个 /jf/pack 轮询都阻塞在锁上直到客户端超时，serve 日志连请求
        # 行都不打，真机症状「无法播放」（2026-10-03 纽伦堡现场：秒开包早已
        # 在盘，点击后 /jf/pack 零日志）。
        if _pack_playable(out_dir, src) or _cache_fresh(out_dir, src, seconds):
            # 磁盘上躺着的是上一会话的秒开 stub（marker seconds 非 0），列表还是
            # VOD+ENDLIST。不开环的话 AVPlayer 播完那 20 秒就停——真机症状
            # 「片子只能放 20 秒」，而这条路根本不打包、serve 日志一片安静。
            # 全片包（seconds==0）和毒包都不碰，见 _open_stub_if_needed。
            _open_stub_if_needed(out_dir)
            self._send_pack_redirect(item_id, m5=rpu_m5)
            return
        # Declared outside the lock so the post-lock spawn can always see it
        # (cache-hit path never assigns it).
        _need_full_upgrade = False
        # 字幕抓取放在持锁前：ffprobe + 字幕 HTTP 要几秒，不该占着打包锁
        # 字幕抓取放在持锁前：ffprobe + 字幕 HTTP 要几秒，不该占着打包锁。
        # 只走本地级（文本轨 → _subs 缓存）：在线腿分钟级，绝不上这条热路径。
        resolution = _subtitle_texts(src, root=self.directory)
        texts = resolution.texts
        if resolution.level:
            print("[serve] 字幕 %s 来自 %s %s" % (
                item_id, resolution.level, resolution.note), flush=True)
        # 同一个 item 的请求（电视重试、点完再点）串行化，避免并发写同一份包
        with _pack_lock_for(item_id):
            # 已有可播产物（秒开段或全片）就绝不再现打：旧实现只问 _cache_fresh(out_dir,
            # src, seconds)，而秒开包的 marker 记的是 INSTANT_PACK_SECONDS、客户端要的是 0.0（全片），
            # 两个数永远不相等 → 每次点击都重新现打并与后台全片包抢锁，
            # /jf/pack 阻塞几十秒到十几分钟，AVPlayer 超时抖连接。真机症状：点片没反应。
            if not _pack_playable(out_dir, src) and not _cache_fresh(out_dir, src, seconds):
                # 毒包整目录淘汰（marker 自称全片实则只有 24 秒）：不给重打
                # 留半份坏产物当基底。判据在 _pack_poisoned。
                try:
                    _meta_now = json.loads(
                        (out_dir / "source.json").read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError):
                    _meta_now = {}
                if _pack_poisoned(_meta_now, out_dir):
                    print(f"[serve] 淘汰毒包 {item_id}，整目录重打", flush=True)
                    robust_rmtree(out_dir)
                # 磁盘闸：连淘汰都腾不出 12GB 就明确回 507。硬写的结局是 ffmpeg
                # 每写一片 ENOSPC、playlist 被冲空，电视侧只剩「播放失败」而
                # serve 日志里埋着真正的 Errno 28（2026-10-03 现场）。
                if not _ensure_disk_room(out_dir.parent, MIN_FREE_BYTES, keep=out_dir):
                    print(f"[serve] 磁盘不足，拒绝打包 {item_id}", flush=True)
                    self.send_error(507, "disk full, pack refused")
                    return
                # 上次并行打包失败留下的 _part* 中间态：既占盘又是脏线索。
                for stale in out_dir.glob("_part*"):
                    robust_rmtree(stale)
                # 首包时长权衡：
                # · 打全片：34 分钟的片要 2~3 分钟，AVPlayer 等 302 超时即放弃，
                #   真机症状就是「点片没反应 / 播放失败」。
                # · 打太短：ffmpeg 的 HLS muxer 只在进程结束时落最终 playlist，
                #   12 秒源只产出 2 片，电视播完即停（后台线程也补不上来，因为
                #   playlist 不增量）。
                # 所以取 WARM_PACK_SECONDS：打包约 20~40s（可接受），且能切出
                # 十几个分片形成完整播放体验；看完全片由缓存+后续重打覆盖。
                warm = min(WARM_PACK_SECONDS, seconds) if seconds else WARM_PACK_SECONDS
                _par_ok = False
                try:
                    if seconds == 0 and INSTANT_FIRST:
                        # 秒开：先打 INSTANT_PACK_SECONDS（几秒完成）让电视立刻
                        # 起播，全片丢后台并行补。避免第一次点片干等几分钟。
                        pack_source(
                            src,
                            out_dir,
                            seconds=INSTANT_PACK_SECONDS,
                            maps=maps,
                            master_uri=f"/_jf/{item_id}/video.m3u8",
                            subtitle_texts=texts,
                            rpu_m5=rpu_m5,
                        )
                        # 秒开包对齐 + 开环：电视播完秒开段后持续轮询同一
                        # URL，后台并进来的全片段让它接着放，不再「只能放
                        # 20 秒」。截断尾段必须一起砍，理由见
                        # _align_stub_to_full_pack。
                        _kept = _align_stub_to_full_pack(out_dir)
                        if _kept:
                            print(f"[serve] 秒开包已开环 {item_id}"
                                  f"（{_kept} 段，可并段续播）", flush=True)
                        _need_full_upgrade = True
                    elif seconds == 0:
                        # 全片直接并行打：实测 34 分钟/5GB 的源单进程要
                        # 2~3 分钟（ffmpeg 只吃 ~5% CPU，瓶颈是单连接拉流），
                        # 4 路并行把墙钟压到约 1/4。失败自动回落单进程预热。
                        if _parallel_full(src, out_dir, maps, texts):
                            _par_ok = True
                        else:
                            pack_source(src, out_dir, seconds=warm, maps=maps,
                                        master_uri=f"/_jf/{item_id}/video.m3u8",
                                        subtitle_texts=texts)
                    else:
                        pack_source(
                            src,
                            out_dir,
                            seconds=warm,
                            maps=maps,
                            master_uri=f"/_jf/{item_id}/video.m3u8",
                            subtitle_texts=texts,
                            rpu_m5=rpu_m5,
                        )
                    if rpu_m5:
                        _need_full_upgrade = False
                except PACK_ERRORS:
                    # 端点必须回 502，不能把连接掐断（客户端只见 http 000）；
                    # 真实原因落进 serve 日志，排障不再现场全盲。
                    traceback.print_exc()
                    self.send_error(502, "pack failed")
                    return
                # 指纹不带 api_key，见 _src_fingerprint
                # 记实际产出的口径：并行全片成功就记 0.0（_cache_fresh 由此
                # 认这份全片包，后续请求秒回）；否则记 warm 让续期去补。
                if seconds == 0 and _par_ok:
                    marker_seconds = 0.0
                elif seconds == 0 and INSTANT_FIRST:
                    # 秒开只产出一段；记实际长度，_maybe_renew_pack 会在
                    # 电视播完这段后并行补全片并把 marker 改成 0.0。
                    marker_seconds = INSTANT_PACK_SECONDS
                else:
                    marker_seconds = warm
                marker_meta = {"src": _src_fingerprint(src), "seconds": marker_seconds}
                if item_name:
                    # 存片名：续跑 worker（_maybe_renew_pack，由 /_jf/<id>/video.m3u8
                    # 触发）拿不到请求参数里的 name，在线字幕腿就又变成「缺片名」。
                    marker_meta["name"] = item_name
                if marker_seconds == 0.0:
                    # plen=源时长，供读路径毒包识别；30 秒以内的短片没有全片
                    # 闸也不需要它。
                    marker_meta["plen"] = _src_duration_seconds(src)
                _write_marker(out_dir, marker_meta)

        # Spawn the full-duration upgrade only after the lock is released:
        # the worker takes the same non-reentrant lock, and holding it while
        # the 302 is still being written made the client see an empty reply.
        if _need_full_upgrade:
            self._spawn_full_pack(src, item_id, maps, name=item_name)
        # 缺任一语言（双语口径 zh/en）就补：无字幕片全没、单语片缺另一半
        # （实测有中文没英文的片，英文永远补不上）。抓取分钟级且只跑守护线程，
        # 绝不占这条 302 请求——AVPlayer 等超时即「点片没反应」。
        # name 由客户端直传（App 知道片名）：靠 src 里的 device api_key 反查
        # /Items 会 401 → 「缺片名，跳过在线检索」→ 补不上。
        # 语言"存在"不等于"够量"：Jellyfin 重导入会留下 1 条 48B 的残轨
        # （9f9b3fe7 现场），按语言名判定会永远不触发在线腿。低于
        # _MIN_SUB_CUES 条 cue 视为缺，走同一补取路径。
        from . import subs

        wanted = {lang for lang, *_ in subs.BILINGUAL_TRACKS}

        def _cue_count(lang: str) -> int:
            return (texts.get(lang) or "").count("-->")

        missing = {
            lang for lang in wanted
            if _cue_count(lang) < _MIN_SUB_CUES
        }
        if missing:
            self._spawn_online_subs(src, item_id, out_dir, name=item_name)

        self._send_pack_redirect(item_id, m5=rpu_m5)

    def _send_pack_redirect(self, item_id: str, *, m5: bool = False) -> None:
        """302 到 master.m3u8：URLSession 与 AVPlayer 都会自动跟随。"""
        # 302 让绝对路径的 master 落地；URLSession（ManifestInspector）与
        # AVPlayer 都会自动跟随。必须指 master.m3u8 而不是
        # media playlist——CODECS="dvh1.05.xx" 与 VIDEO-RANGE=PQ 只写在 master
        # 里（playlist.py 论证），直出 media playlist 会把这两个信号全
        # 丢掉，tvOS 不走 DV 解码通路。2026-09-27 起徽标不亮的根因。
        self.send_response(302)
        suffix = "_m5" if m5 else ""
        self.send_header("Location", f"/_jf/{item_id}{suffix}/master.m3u8")
        self.send_header("Content-Length", "0")
        self.end_headers()


    def _jf_subs(self) -> None:
        """按需取某片的字幕文本：GET /jf/subs?src=<匿名静态流>[&id=<itemId>]。

        返回 {"id":…, "level": "jellyfin|cache", "texts": {"zh": "<vtt>", "en": "<vtt>"}}。
        走的是打包那条路的同款解析（_subtitle_texts：ffprobe 源文件 → Jellyfin 文本轨
        → _subs/ 缓存），所以拿到的轨比 App 自己按条目接口列的更全。
        """
        query = parse_qs(urlsplit(self.path).query)
        src = (query.get("src") or [""])[0]
        item_id = (query.get("id") or [""])[0]
        if not _valid_pack_src(src):
            # 与 /jf/pack 同一口径：只允许内网 http 地址。
            self.send_error(400, "src must be a private-network http url")
            return
        from . import subs

        try:
            res = _subtitle_texts(src, root=self.directory)
        except Exception:
            traceback.print_exc()
            res = SubtitleResolution()
        payload = {}
        for lang, text in (res.texts or {}).items():
            try:
                payload[lang] = subs.to_vtt(text).decode("utf-8", "replace")
            except Exception:
                continue
        print(
            "[serve] /jf/subs %s：%s（%s）"
            % (item_id or "?", "有" if payload else "无", res.level or "-"),
            flush=True,
        )
        body = json.dumps(
            {"id": item_id, "level": res.level, "texts": payload}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _jf_probe(self) -> None:
        """坏源探测：GET /jf/probe?src=<匿名静态流>[&id=<itemId>]。

        只读：不起 ffmpeg、只跑一次 ffprobe（对 http 输入只发 Range 请求，
        局域网 5GB 的 MKV 实测 0.6s 完成），所以 App 可以在点片前先问一句
        「这个源能不能修」，再决定是走重封装播放还是告诉用户重新下载。

        响应（200，JSON）：
          {"ok": true,  "container": "matroska", "video_codec": "hevc",
           "duration": 3600.0, "size": ..., "dovi": true}
          {"ok": false, "reason": "ffprobe 失败：..."}
        """
        query = parse_qs(urlsplit(self.path).query)
        src = (query.get("src") or [""])[0]
        item_id = (query.get("id") or [""])[0]
        if not _valid_pack_src(src):
            # 与 /jf/pack 同一口径：只允许内网 http 地址，防止被拿去探测任意地址。
            self.send_error(400, "src must be a private-network http url")
            return
        try:
            raw = ffprobe_json(src)
            info = parse_probe_json(raw, Path(src))
        except NotProbeable as exc:
            self._send_probe_json({"ok": False, "id": item_id,
                                   "reason": _redact_secrets(str(exc))})
            return
        except Exception as exc:  # noqa: BLE001 —— 探测异常一律按「不可修」回
            self._send_probe_json({"ok": False, "id": item_id,
                                   "reason": _redact_secrets("探测异常：%s" % (exc,))})
            return
        self._send_probe_json({
            "ok": True,
            "id": item_id,
            "container": info.format_name,
            "video_codec": info.video.codec,
            "width": int(info.video.width),
            "height": int(info.video.height),
            "duration": round(float(info.duration), 1),
            "size": int(info.size),
            "audio_codec": info.audio_codec,
            "dovi": info.dovi is not None,
        })

    def _send_probe_json(self, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _jf_purge(self) -> None:
        """App 删远端影片后联动删本机 pack 缓存：GET /jf/purge?id=<itemId>。

        Jellyfin DELETE /Items 只删服务器那一侧，本机 _jf/<id>（一部 4K DV
        5~21GB）没人动就成了孤儿包，磁盘迟早被吃满。带 id 走 _pack_lock_for
        同锁：不能在一部片正在后台补全片的 worker 脚下抽目录。抢不到锁就
        503 让 App 稍后重试（App 侧失败只记日志，JF 删除已成功）。
        """
        query = parse_qs(urlsplit(self.path).query)
        item_id = (query.get("id") or [""])[0]
        # 点引用既是合法文件名又能穿过 ID_PATTERN（点就在字符类里），而 pathlib
        # 不会提前展开它们：id=.. 时 out_dir.parent 依旧等于 cache，rmtree 会把
        # 整个服务根目录一起端走。resolve 后必须仍是 _jf 下的一级子目录。
        if not ID_PATTERN.fullmatch(item_id) or item_id.strip(".") == "":
            self.send_error(400, "bad id")
            return
        cache = Path(self.directory) / "_jf"
        out_dir = cache / item_id
        cache_root = cache.resolve()
        try:
            target = out_dir.resolve().relative_to(cache_root)
        except ValueError:
            self.send_error(400, "bad id")
            return
        if not target.parts or len(target.parts) != 1:
            self.send_error(400, "bad id")
            return
        lock = _pack_lock_for(item_id)
        if not lock.acquire(timeout=5.0):
            self.send_error(503, "pack in progress")
            return
        try:
            existed = out_dir.exists()
            freed = _dir_size_bytes(out_dir) if existed else 0.0
            if existed:
                robust_rmtree(out_dir)
            # 海报兜底产物一起删：App 里删片要「本地彻底删除」，抽帧海报
            # 虽是增强项也不该在片删掉后继续占着 _posters。
            poster = Path(self.directory) / "_posters" / (item_id + ".jpg")
            if poster.exists():
                poster.unlink(missing_ok=True)
            # 墙卡缩放缓存一起删：同名不同尺寸一删一片。item_id 已过
            # ID_PATTERN（无 glob 元字符），glob 爬不出去。
            img_dir = Path(self.directory) / "_posters" / IMG_CACHE_SUBDIR
            for cached in img_dir.glob(item_id + "_*.jpg"):
                cached.unlink(missing_ok=True)
        finally:
            lock.release()
        print("[serve] purge %s：释放 %.2fGB（existed=%s）" % (item_id, freed / 2**30, existed), flush=True)
        payload = {"id": item_id, "existed": bool(existed), "freed_bytes": int(freed)}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _jf_poster(self) -> None:
        """海报兜底端点：GET /jf/poster?id=<itemId>&src=<匿名静态流>。

        Jellyfin 侧无 Primary 图的条目（现场 5 部：iw3、Sean.Combs 纪录片
        4 集），App 的 posterURL 拿不到 tag 时回落这里。命中缓存直接发图；
        未命中起后台抽帧线程（同 item 去重 + 全局 2 路信号量），本次回 404
        让卡片显示占位图——同步抽一帧要 5~20s，占着电视的海报请求会把整面
        墙的加载拖死。下次进片库页海报即在（PosterImage 每 URL 只加载一次）。
        """
        query = parse_qs(urlsplit(self.path).query)
        item_id = (query.get("id") or [""])[0]
        src = (query.get("src") or [""])[0]
        if not ID_PATTERN.fullmatch(item_id) or item_id.strip(".") == "":
            self.send_error(400, "bad id")
            return
        if not _valid_pack_src(src):
            self.send_error(400, "bad src")
            return
        posters = Path(self.directory) / "_posters"
        dest = posters / (item_id + ".jpg")
        # 与 _jf_purge 同一道防越界：resolve 后必须仍停在 _posters 一级。
        try:
            dest.resolve().relative_to(posters.resolve())
        except ValueError:
            self.send_error(400, "bad id")
            return
        if dest.exists():
            self._send_poster(dest)
            return
        if _poster_bad_recent(item_id):
            self.send_error(404, "poster source dead")
            return
        with _POSTER_GUARD:
            fresh = item_id not in _POSTER_INFLIGHT
            if fresh:
                _POSTER_INFLIGHT.add(item_id)
        if fresh:
            print(f"[serve] 海报抽帧入队 {item_id}", flush=True)
            threading.Thread(
                target=self._poster_worker, args=(src, dest, item_id), daemon=True
            ).start()
        # 404 而不是挂起：占位图先顶上，抽帧完下一次进页即真图。
        self.send_error(404, "poster pending")

    def _poster_worker(self, src: str, dest: Path, item_id: str) -> None:
        try:
            with _POSTER_SEM:
                _make_poster(src, dest)
                print(f"[serve] 海报抽帧完成 {item_id}", flush=True)
        except Exception as exc:
            with _POSTER_GUARD:
                _POSTER_BAD[item_id] = time.monotonic()
            head = str(exc).strip().splitlines()
            detail = head[0][:160] if head else exc.__class__.__name__
            print(
                f"[serve] 海报抽帧失败 {item_id}（源无有效媒体流，负缓存 "
                f"{int(_POSTER_BAD_TTL)}s）：{exc.__class__.__name__}: {detail}",
                flush=True,
            )
        finally:
            with _POSTER_GUARD:
                _POSTER_INFLIGHT.discard(item_id)

    def _send_poster(self, dest: Path) -> None:
        self._send_image(dest.read_bytes())

    def _send_image(self, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        # 海报落盘后不再变（换片源=新 item id），给一小时缓存少拉几趟。
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _jf_img(self) -> None:
        """主海报墙卡代理：GET /jf/img?id=<itemId>&src=<片源URL>[&w=&h=&q=]。

        65 部在 Jellyfin 侧有 Primary 海报共 14.7MB，而墙卡在 4K 面板上
        只 400~600px 宽——原图九成字节被客户端当场缩掉。这里按 600 宽 q88
        向 Jellyfin 要缩放图，落 _posters/img/<id>_600w_q88.jpg，一墙从
        14.7MB 降到 ~3.1MB（三种缩放语义的实测对比见 poster 模块 docstring）。

        尺寸/质量由 dvplay 给：不传走默认档（600 宽、不裁、保宽高比，画面
        与今天完全一致只是变小）；要统一 2:3 方卡就传 h，Jellyfin 会裁好
        600x900；全屏背景图传大一点的 w/h。授权沿用 src 里的 api_key——
        token 是会过期的秘密，不另存、不落盘。上游 404（无 Primary 图）
        原样透传，客户端据此回落 /jf/poster 抽帧兜底。
        """
        query = parse_qs(urlsplit(self.path).query)
        item_id = (query.get("id") or [""])[0]
        src = _reattach_src_token((query.get("src") or [""])[0], query)
        if not ID_PATTERN.fullmatch(item_id) or item_id.strip(".") == "":
            self.send_error(400, "bad id")
            return
        if not _valid_pack_src(src):
            self.send_error(400, "bad src")
            return
        try:
            width, height, quality = img_size_params(
                (query.get("w") or [DEFAULT_IMG_W])[0],
                (query.get("h") or [None])[0],
                (query.get("q") or [DEFAULT_IMG_Q])[0],
            )
        except ValueError:
            self.send_error(400, "bad size")
            return
        posters = Path(self.directory) / "_posters"
        try:
            dest = img_cache_path(posters, item_id, width, height, quality)
            # 与 _jf_purge 同一道防越界：resolve 后必须仍停在 _posters 一级。
            dest.resolve().relative_to(posters.resolve())
        except ValueError:
            self.send_error(400, "bad id")
            return
        if dest.exists():
            self._send_poster(dest)
            return
        try:
            upstream = resized_image_url(item_id, src, width, height, quality)
        except ValueError:
            self.send_error(400, "bad src")
            return
        try:
            with _IMG_FETCH_SEM:
                status, data = _fetch_img(upstream)
        except Exception as exc:
            print(f"[serve] /jf/img 上游取图失败 {item_id}："
                  f"{exc.__class__.__name__}: {exc}", flush=True)
            self.send_error(502, "upstream failed")
            return
        if status in (400, 404):
            # Jellyfin 侧没有 Primary 图。实测：条目不存在或无 Primary 图时
            # 这个端点回的是 400（不是 404），两种都当"没有主图"处理——回 404
            # 让客户端回落 /jf/poster 抽帧兜底，而不是看见一张破图。
            self.send_error(404, "no primary image")
            return
        if status != 200 or not data:
            self.send_error(502, "upstream status %d" % status)
            return
        if len(data) > IMG_MAX_BYTES:
            # 缩放过的海报不可能这么大：上游多半回了原图或错误页，不落盘。
            self.send_error(502, "upstream image too large")
            return
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.parent / (dest.name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        except OSError as exc:
            # 落盘失败（磁盘满/权限）不该让整面墙看不了图：内存里这份照发。
            print(f"[serve] /jf/img 缓存落盘失败 {item_id}：{exc}", flush=True)
        self._send_image(data)

    def _spawn_full_pack(self, src: str, item_id: str, maps: tuple[str, ...],
                         name: str = "") -> None:
        """后台补全片：首包只打了 FAST_PACK_SECONDS 秒，这里接着打完整片。

        跑在 daemon 线程里，不阻塞 302 响应。补完后把 source.json 的 seconds
        改回 0.0，这样 _cache_fresh 之后会认这份全片包，AVPlayer 拉到尾片时
        自然接上，无需重新点片。
        """
        def worker() -> None:
            out_dir = Path(self.directory) / "_jf" / item_id
            # 同 item 去重：秒开期间连点会攒下多个 worker，旧代码 34 个同时
            # 拉流把 Jellyfin 压到逐个断流——毒包事故的直接推手。
            with _FULL_PACK_GUARD:
                if item_id in _FULL_PACK_INFLIGHT:
                    return
                _FULL_PACK_INFLIGHT.add(item_id)
            try:
                if not _ensure_disk_room(out_dir.parent, MIN_FREE_BYTES, keep=out_dir):
                    print(f"[serve] 磁盘不足，取消 {item_id} 后台全片打包", flush=True)
                    return
                resolution = _subtitle_texts(src, root=self.directory)
                texts = resolution.texts
                # 全局最多 2 路全片 ffmpeg；信号量在 item 锁外层，锁序一致
                # （SEM → item lock），不会和 _jf_pack 的持锁路径打结。
                with _FULL_PACK_SEM:
                    with _pack_lock_for(item_id):
                        try:
                            for stale in out_dir.glob("_part*"):
                                robust_rmtree(stale)
                            # 排队复查：等锁/等信号量时前一个 worker 可能已把
                            # 全片打完并把 marker 翻成 0.0。不复查就把整片再
                            # 拉一遍——白耗约 10 分钟 4 路 ffmpeg，还把磁盘推
                            # 向 ENOSPC（502/播放失败的直接推手）。
                            _marker = out_dir / "source.json"
                            if _marker.exists() and (out_dir / "video.m3u8").exists():
                                try:
                                    _meta = json.loads(_marker.read_text(encoding="utf-8"))
                                except (OSError, json.JSONDecodeError):
                                    _meta = {}
                                if (_meta.get("seconds") == 0.0
                                        and _meta.get("src") == _src_fingerprint(src)
                                        and not _pack_poisoned(_meta, out_dir)):
                                    return
                            # 换装进兄弟临时目录：绝不在播 stub 上原地重写
                            # video.m3u8（ffmpeg 开写即截断成 1 段 →
                            # AVPlayer 中场播放失败）。
                            _pack_full_swap(src, out_dir, maps, texts, item_id,
                                        name=name)
                            if not texts:
                                self._spawn_online_subs(src, item_id, out_dir)
                        except Exception:
                            traceback.print_exc()
            finally:
                with _FULL_PACK_GUARD:
                    _FULL_PACK_INFLIGHT.discard(item_id)

        # The caller holds _pack_lock_for(item_id) while we are spawned, and
        # the warm segments it just wrote are being served to the TV right now.
        # The lock is not reentrant, so the worker blocks until the request
        # thread releases it, then repacks to full duration.
        threading.Thread(target=worker, daemon=True).start()

    def _spawn_online_subs(self, src: str, item_id: str, out_dir: Path,
                           name: str = "") -> None:
        """后台在线补字幕：只在本地级颗粒无收时值得跑，绝不进 302 热路径。

        抓到的字幕落 _subs/ 缓存，并给已在播的包只换字幕轨；失败落负缓存，
        TTL 内不重试。同 item 去重 + 守护线程：serve 退出不留活口。
        """
        with _ONLINE_GUARD:
            if item_id in _ONLINE_INFLIGHT:
                return
            _ONLINE_INFLIGHT.add(item_id)

        def worker() -> None:
            try:
                receipt = _online_subs_body(self.directory, src, item_id, out_dir, name=name)
                print("[serve] 在线字幕 %s：%s" % (item_id, receipt), flush=True)
            finally:
                with _ONLINE_GUARD:
                    _ONLINE_INFLIGHT.discard(item_id)

        threading.Thread(target=worker, daemon=True,
                         name=f"dvpack-subonline-{item_id}").start()


def _has_chinese(text: str) -> bool:
    """片名含中文（CJK 统一表意文字）即判定为中文视频。"""
    return any("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" for ch in text)


def _subtitle_texts(src: str, *, root: str | Path | None = None,
                    info=None) -> SubtitleResolution:
    """本地级字幕解析：L1 Jellyfin 文本轨 → L2 _subs/ 缓存。

    在线腿（subfetch 公网抓取）绝不在这里跑——分钟级，AVPlayer 等 302 超时
    就是「点片没反应 / 播放失败」。在线由后台 worker（_spawn_online_subs）
    触发，抓完只给 master 换字幕轨。ffprobe / 字幕 HTTP 任何一步失败都静默
    降级成无字幕：字幕是增强项，不是播放前提。

    root 给 serve 根目录时才启用 L2 缓存；info 可复用调用方已探过的 SourceInfo，
    省一次 ffprobe。
    """
    from .subsource import resolve_local_texts, subtitle_cache_dir

    try:
        from .relay import ffmpeg_visible_source
        from .probe import ffprobe_json, parse_probe_json
        fetch = ffmpeg_visible_source(src)
        if info is None:
            info = parse_probe_json(ffprobe_json(fetch), Path(src))
    except Exception:
        traceback.print_exc()
        return SubtitleResolution()
    cache_dir = subtitle_cache_dir(root, _src_fingerprint(src)) if root else None
    return resolve_local_texts(src, info, cache_dir=cache_dir)


def _jf_item_name(src: str, item_id: str) -> str:
    """在线腿的检索片名：Jellyfin /Items/<id> 的 Name。

    src 里只有 stream.mkv 这种 URL 尾名，拿去搜字幕必空；拿不到真片名就
    返回空串，在线腿整体跳过（fetch_online_texts 见空名即退）。
    """
    try:
        from .jfmeta import item_name, token_from_src
        parts = urlsplit(src)
        token = token_from_src(src)
        if not token:
            return ""
        return item_name(f"{parts.scheme}://{parts.netloc}", token, item_id)
    except Exception:
        traceback.print_exc()
        return ""


def _online_subs_body(directory, src: str, item_id: str, out_dir: Path,
                      name: str = "") -> str:
    """在线字幕腿同步体（serve 后台线程 / prewarm 批处理调用）：抓 → 落缓存 → 只换字幕轨。

    回执一句话给 serve 日志。全程兜异常：在线腿炸了也不能影响播放。
    步骤与 subsource 分级一一对应，换序先读 subsource docstring。

    name 由调用方直传真片名（prewarm 枚举时就有真名）：Jellyfin 任何一次
    新登录都会把旧 token 的 /Items 权限踢掉（2026-10-18 实测），靠
    _jf_item_name 从 src 反查只会 401「缺片名」空转——调用方有名就别再
    麻烦 /Items。serve 后台线程没有现成名，留空走反查。
    """
    from . import subs, subsource

    # 中文视频跳过的是「为中文内容找中文字幕」；补英文不在其列——
    # 国产剧 en 轨残缺（9f9b3fe7 现场）正是在线腿要补的场景。目标语言里
    # 只剩 zh 一门（且片名是中文）时才没有在线检索的价值。
    if name and _has_chinese(name) and set(subsource.LANGS) <= {"zh"}:
        return "中文视频，跳过字幕"

    if not subsource.online_enabled():
        return "在线腿已关（%s=0）" % subsource.ONLINE_ENV
    cache_dir = subsource.subtitle_cache_dir(directory, _src_fingerprint(src))
    if subsource.cache_blocked(cache_dir):
        return "负缓存期内，跳过"
    if not name:
        name = _jf_item_name(src, item_id)
    texts, note = subsource.fetch_online_texts(
        src=src, item_id=item_id, name=name, out_dir=out_dir)
    if not texts:
        subsource.record_online_failure(cache_dir, note)
        return "未拿到：%s" % note
    subsource.save_cached_texts(cache_dir, texts, subsource.ONLINE)
    # 只换字幕轨必须进 item 锁：_pack_full_swap 在同一把锁下整体换装，
    # 并发时升级会写进即将被抛弃的旧 inode（RENAME_SWAP 换的是目录本身）。
    # master 不存在（正在打临时目录）也在这里变成一句失败回执——缓存已落，
    # 下次续期/重打包自然带上字幕。
    try:
        with _pack_lock_for(item_id):
            tracks = subs.upgrade_master_subtitles(out_dir, texts)
    except Exception:
        traceback.print_exc()
        return "已入缓存，master 升级失败（%s）" % note
    if not tracks:
        return "已入缓存，master 已有字幕轨（%s）" % note
    return "轨 %s（%s）" % ("+".join(t.language for t in tracks), note)


def _parallel_full(src, out_dir, maps, subtitle_texts=None):
    """全片打包走并行分块：源拉取是瓶颈（单进程只吃 ~5% CPU），
    4 路同时拉把墙钟压到约 1/4。失败时调用方退回单进程。"""
    # 2026-10-04 实测判决：并行分块在 chunk 接缝处音频 tfdt 链真实断裂
    # （纽伦堡 _real120 短测报 off -0.391s，比好包的 ±0.025s 差一个数量级），
    # 而单进程 pack_source 全程无 -ss、音画同源起步，8 分钟出 1436 段全片，
    # 逐段实测 a-v 只 0.000~0.084s。既然单进程又快又对，默认不再并行，
    # 免得每次点片先白烧 20G 磁盘和十几分钟再回退。要恢复并行先修
    # parpack 的 audio tfdt 接缝偏移，再设 DVPACK_PARALLEL=1 放行。
    if os.environ.get("DVPACK_PARALLEL") != "1":
        return False
    try:
        from .parpack import parallel_pack, ParallelPackError
        from .relay import ffmpeg_visible_source
        from .probe import ffprobe_json, parse_probe_json
        from .remux import (VIDEO_AUDIO_MAPS, dv_signalling_bsf,
                            source_full_range, audio_pack_mode)
        from .jfpack import _source_colorimetry
        from pathlib import Path as _P
        fetch = ffmpeg_visible_source(src)
        info = parse_probe_json(ffprobe_json(fetch), _P(src))
        # 与 jfpack.pack_source 同一道闸：master 的 CODECS 必须和实际
        # init/media 逐字一致。不认识的音轨（dts 等）转码 aac——既不是塞
        # 原轨也不是静音。declared/transcode 一起透传给 parallel_pack。
        maps, declared_audio, transcode_audio = audio_pack_mode(info, maps)
        # source=info 让 parpack 复用 playlist.py 的权威 master 构建器，全片
        # 包的 master.m3u8 与秒开包逐字一致（CODECS=hvc1 + VIDEO-RANGE +
        # SUPPLEMENTAL-CODECS）。缺了它 parpack 会退回自己手搓 master。
        parallel_pack(fetch, out_dir, seconds=0.0, segment_seconds=6.0,
                      workers=4, maps=maps,
                      colorimetry=_source_colorimetry(info)
                          or ("bt2020", "smpte2084", "bt2020nc"),
                      full_range=source_full_range(info),
                      bsf=dv_signalling_bsf(info),
                      setts="setts=pts=PTS-STARTPTS:dts=DTS-STARTDTS",
                     audio_codec=declared_audio,
                     transcode_audio=transcode_audio,
                      source=info,
                      subtitle_texts=subtitle_texts)
        return True
    except ParallelPackError:
        return False
    except Exception:
        traceback.print_exc()
        return False


def stream_file(handle, sink, remaining: int, *, chunk: int = 256 * 1024) -> int:
    """把 handle 的 remaining 字节写进 sink，客户端中途走掉就安静收场。

    AVPlayer 和 ffprobe 都会发起推测性请求再半路断开（切码率、seek、探测分片头），
    届时往 socket 写会抛 ConnectionResetError。不吞掉它会刷屏 traceback，
    真机排障时把有价值的日志埋掉。
    """
    sent = 0
    try:
        while remaining > 0:
            block = handle.read(min(chunk, remaining))
            if not block:
                return sent
            sink.write(block)
            sent += len(block)
            remaining -= len(block)
    except (ConnectionResetError, BrokenPipeError, TimeoutError):
        return sent
    return sent


def _loopback_src_allowed() -> bool:
    """是否放行回环地址（127.0.0.0/8）做 /jf/pack 的 src。

    默认**不放行**：这个校验兼做 SSRF 闸（src 是客户端给的、服务端代抓）。
    但把 serve 搬到**与 Jellyfin 同机**（serve 跑在 NUC9、源走 127.0.0.1:8096）时，
    127.0.0.1 天然就是私网，必须显式开：`DVPACK_ALLOW_LOOPBACK_SRC=1`。
    """
    return os.environ.get("DVPACK_ALLOW_LOOPBACK_SRC", "").strip().lower() in ("1", "true", "yes")


def _is_private_ipv4(address: str) -> bool:
    """RFC1918 私网判定：10/8、172.16/12、192.168/16。

    不能直接用 `ipaddress.is_private`——标准库里 198.18.0.0/15（基准测试段）
    也算 private，而那正是一众 TUN 代理（Surge/Clash 一类）的默认网卡地址，
    拿它喂给电视等于把不可达地址打印出去。

    回环 127/8 默认也算非私网（见 _loopback_src_allowed）：同机部署时用环境变量显式开。
    """
    parts = address.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return False
    first, second = int(parts[0]), int(parts[1])
    if not (0 <= first <= 255 and 0 <= second <= 255):
        return False
    if first == 127 and _loopback_src_allowed():
        return True
    if first == 10:
        return True
    if first == 172 and 16 <= second <= 31:
        return True
    return first == 192 and second == 168


def _posix_iface_addresses() -> list[str]:
    """getifaddrs 枚举全部网卡的 IPv4 地址（含 TUN），一条都不漏。

    纯 ctypes 零依赖；取地址失败或平台没有 getifaddrs 时返回空列表，
    由调用方退回老策略。
    """
    import ctypes
    from ctypes.util import find_library

    # macOS/BSD 的 sockaddr 带 sa_len 前缀、sa_family_t 是 1 字节；Linux 没有
    # sa_len、sa_family_t 是 2 字节主机字节序。只有 family 的宽度和位置不同，
    # sin_addr 两边都在偏移 4，按平台挑视图。
    if sys.platform == "linux":
        class sockaddr_in(ctypes.Structure):
            _fields_ = (
                ("sin_family", ctypes.c_uint16),
                ("sin_port", ctypes.c_uint16),
                ("sin_addr", ctypes.c_ubyte * 4),
                ("sin_zero", ctypes.c_ubyte * 8),
            )
    else:
        class sockaddr_in(ctypes.Structure):
            _fields_ = (
                ("sin_len", ctypes.c_ubyte),
                ("sin_family", ctypes.c_ubyte),
                ("sin_port", ctypes.c_uint16),
                ("sin_addr", ctypes.c_ubyte * 4),
                ("sin_zero", ctypes.c_ubyte * 8),
            )

    class ifaddrs(ctypes.Structure):
        pass

    ifaddrs._fields_ = (
        ("ifa_next", ctypes.POINTER(ifaddrs)),
        ("ifa_name", ctypes.c_char_p),
        ("ifa_flags", ctypes.c_uint),
        ("ifa_addr", ctypes.POINTER(sockaddr_in)),
        ("ifa_netmask", ctypes.POINTER(sockaddr_in)),
        ("ifa_dstaddr", ctypes.POINTER(sockaddr_in)),
        ("ifa_data", ctypes.c_void_p),
    )

    libc = ctypes.CDLL(find_library("c") or "libc.so.6", use_errno=True)
    libc.getifaddrs.argtypes = (ctypes.POINTER(ctypes.POINTER(ifaddrs)),)
    libc.freeifaddrs.argtypes = (ctypes.POINTER(ifaddrs),)
    head = ctypes.POINTER(ifaddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return []
    addresses: list[str] = []
    try:
        entry = head
        while entry:
            sockaddr = entry.contents.ifa_addr
            if sockaddr and sockaddr.contents.sin_family == socket.AF_INET:
                addresses.append(socket.inet_ntoa(bytes(sockaddr.contents.sin_addr)))
            entry = entry.contents.ifa_next
    finally:
        libc.freeifaddrs(head)
    return addresses


def _windows_iface_addresses() -> list[str]:
    """GetAdaptersInfo 枚举全部网卡的 IPv4 地址表（iphlpapi）。

    TUN 网卡也会出现在表里，跟着一起被 `_is_private_ipv4` 过滤掉。
    """
    import ctypes

    class IP_ADDR_STRING(ctypes.Structure):
        pass

    IP_ADDR_STRING._fields_ = (
        ("Next", ctypes.POINTER(IP_ADDR_STRING)),
        ("IpAddress", ctypes.c_char * 16),
        ("IpMask", ctypes.c_char * 16),
        ("Context", ctypes.c_ulong),
    )

    class IP_ADAPTER_INFO(ctypes.Structure):
        pass

    IP_ADAPTER_INFO._fields_ = (
        ("Next", ctypes.POINTER(IP_ADAPTER_INFO)),
        ("ComboIndex", ctypes.c_ulong),
        ("AdapterName", ctypes.c_char * 256),
        ("Description", ctypes.c_char * 128),
        ("AddressLength", ctypes.c_uint),
        ("Address", ctypes.c_byte * 8),
        ("Index", ctypes.c_ulong),
        ("Type", ctypes.c_uint),
        ("DhcpEnabled", ctypes.c_uint),
        ("CurrentIpAddress", ctypes.POINTER(IP_ADDR_STRING)),
        ("IpAddressList", IP_ADDR_STRING),
        ("GatewayList", IP_ADDR_STRING),
        ("DhcpServer", IP_ADDR_STRING),
        ("HaveWins", ctypes.c_int),
        ("PrimaryWinsServer", IP_ADDR_STRING),
        ("SecondaryWinsServer", IP_ADDR_STRING),
        ("LeaseObtained", ctypes.c_ulonglong),
        ("LeaseExpires", ctypes.c_ulonglong),
    )

    iphlpapi = ctypes.WinDLL("iphlpapi")
    GetAdaptersInfo = iphlpapi.GetAdaptersInfo
    GetAdaptersInfo.argtypes = (ctypes.POINTER(IP_ADAPTER_INFO), ctypes.POINTER(ctypes.c_ulong))
    size = ctypes.c_ulong()
    ERROR_BUFFER_OVERFLOW = 111  # 第一次调用只问要多大缓冲区
    if GetAdaptersInfo(None, ctypes.byref(size)) != ERROR_BUFFER_OVERFLOW:
        return []
    buffer = ctypes.create_string_buffer(size.value)
    first = ctypes.cast(buffer, ctypes.POINTER(IP_ADAPTER_INFO))
    if GetAdaptersInfo(first, ctypes.byref(size)) != 0:
        return []
    addresses: list[str] = []
    adapter = first
    while adapter:
        node = adapter.contents.IpAddressList
        while node:
            addresses.append(node.IpAddress.decode("ascii"))
            node = node.Next
        adapter = adapter.contents.Next
    return addresses


def _lan_rank(address: str) -> int:
    """私网段内部的优先级：192.168 在家用路由器里占比最高，其次 172.16/12、10/8。

    机器同时挂企业 VPN（10/8）和家用 LAN 时，按这个顺序才大概率命中电视所在网段。
    """

    first = int(address.split(".")[0])
    if first == 192:
        return 0
    if first == 172:
        return 1
    return 2


def _default_route_address() -> str | None:
    """UDP connect 不发包，只是让内核报默认路由的源地址，所以不需要外网通。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_socket:
        probe_socket.connect(("8.8.8.8", 80))
        return probe_socket.getsockname()[0]


def lan_address() -> str:
    """本机在局域网里的地址，不是 127.0.0.1——电视连不上回环。

    先枚举网卡、取 RFC1918 私网段里最像家用路由器的一段（实测：Mac 上
    TUN 代理把默认路由劫到 198.18.0.1，老实现只做 UDP connect，打印给
    Apple TV 的 URL 根本连不上）。枚举一无所获才退回默认路由探测。
    """
    addresses = _windows_iface_addresses() if os.name == "nt" else _posix_iface_addresses()
    private = sorted(
        (address for address in addresses if _is_private_ipv4(address)),
        key=lambda address: (_lan_rank(address), address),
    )
    if private:
        return private[0]
    return _default_route_address() or "127.0.0.1"


def _raise_fd_limit() -> None:
    """把 RLIMIT_NOFILE 软限抬到硬限。

    serve 常被 nohup/setsid 脱到 launchd 名下，继承到的软限只有 256。
    结合 HTTP/1.1 keep-alive 的连接漏水，百来个带宽就会 EMFILE。
    """
    if resource is None:
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ValueError, OSError):
        return
    target = hard if hard != resource.RLIM_INFINITY else max(soft, 8192)
    if target <= soft:
        return
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError):
        pass


def serve(root: str | Path, port: int = 8765, *, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    _raise_fd_limit()
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"目录不存在：{root}")
    httpd = ThreadingHTTPServer(
        (host, port), partial(HlsRequestHandler, directory=str(root))
    )
    return httpd
