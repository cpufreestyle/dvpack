"""海报墙供给链：Jellyfin 主海报的墙卡尺寸代理 + 无海报条目的抽帧兜底评分。

存在理由（2026-11-09 全库实测，D:\\movie 68 部，Jellyfin 12.1）：65 部在
Jellyfin 侧有 Primary 海报，合计 14.7MB——但形状是混的：46 张是 16:9 剧照
（3840x2160 那种），只有 9 张是 2:3 海报（2060x3000），另有 10 张 2:1。
电视端海报墙每次进片库页把这批原图整个拉一遍，而墙卡在 4K 面板上也就
400~600px 宽：原图九成字节被客户端当场缩掉，纯粹是拿局域网带宽和 Apple
TV 的解码内存换一次"先看到大图再缩"。Jellyfin 自带服务端缩放，
dvplay 的 posterURL 却没带这些参数。

缩放语义（同一批图实测三种参数，字节数是 65 张主海报合计）：
    width=600                     等比不裁：16:9 出 600x338 22KB、2:3 出
                                  600x874 150KB，全库 ~3.1MB（省 79%）
    width=600&height=900          裁方图：全部出成 600x900，全库 ~4.8MB
                                  （省 68%）
    fillWidth=600&fillHeight=900  覆盖式缩放不裁：16:9 被撑到 1600x900，
                                  全库 ~9.5MB（只省 36%）
默认走第一种：不裁就不会改变客户端今天看到的画面；要统一 2:3 卡片的墙
自己传 height，Jellyfin 就会裁好方图。

本模块把三件纯函数交给 serve：

1. resized_image_url —— 把 dvplay 手里的片源 URL（/Videos/<srcId>/
   stream.<容器>?static=true&api_key=<token>）改写成该条目主海报的缩放
   URL。授权沿用 src 里的 api_key：token 是会过期的秘密，不另存、不落盘。
2. img_cache_path —— 缩放产物的落点：不裁是 _posters/img/<id>_600w_q88.jpg，
   裁方图是 _posters/img/<id>_600x900_q88.jpg。一个参数组合一个文件，换尺寸、
   裁与不裁都不互相污染。
3. 抽帧兜底的候选时间点与画质评分（frame_candidates / frame_score /
   parse_signalstats）—— 替掉 serve 里原来"JPEG >= 4000B 就算不黑"的粗
   heuristic：台标帧有字形，体积照样过 4000B。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

# 墙卡标准宽度：4K 面板上卡片也就 400~600px 宽，600 有 1.2x 余量。与
# _make_poster 抽帧兜底同一把尺（见 serve._grab_poster_frame 的 600x900
# 缩放——兜底图本来就是从帧里裁出来的方图，这里不裁是为了主图零视觉变化）。
DEFAULT_IMG_W = 600
#: 默认高度 None = 不裁（只按宽度等比缩放）。理由见模块 docstring 的实测
#: 三种语义对比：裁方图要客户端明确要（统一 2:3 卡片），不裁才是零视觉
#: 变化的默认。传了 height 则 Jellyfin 裁成正好 width x height。
DEFAULT_IMG_H: int | None = None
#: 质量拐点（width=600 实测）：q80 比 q88 再省 ~27% 字节，海报上的标题字
#: 开始发毛；q92 比 q88 多花 ~27%。88 是墙卡尺寸下的甜点。
DEFAULT_IMG_Q = 88

IMG_CACHE_SUBDIR = "img"

# 与 serve 的 ID_PATTERN 同口径：Jellyfin item id 是 32 位十六进制，放宽到
# 64 字符的 url-safe 集。纯点号 id（..、...）必须拒——pathlib 不提前展开
# 它们，glob/拼接时能爬到缓存根外面去。
_ITEM_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# 尺寸/质量的合法区间。越界一律 400 而不是猜：猜大猜小都会让 Jellyfin 白
# 做一次缩放，而墙上 68 个请求一起猜就是 68 次白工。
IMG_W_LIMITS = (64, 2048)
IMG_H_LIMITS = (64, 2048)
IMG_Q_LIMITS = (30, 100)

#: 单张代理图的大小上限。海报再大也大不过这个数；超了只可能是上游返回了
#: 别的东西（错误页/原图没缩放），宁可拒也不往磁盘里写。
IMG_MAX_BYTES = 8 << 20


def check_item_id(item_id: str) -> str | None:
    """item id 的拒绝原因；None = 放行。与 serve._jf_poster 同口径。"""
    if not _ITEM_ID.fullmatch(item_id) or item_id.strip(".") == "":
        return "bad id"
    return None


def resized_image_url(item_id: str, src: str, width: int = DEFAULT_IMG_W,
                      height: int | None = DEFAULT_IMG_H,
                      quality: int = DEFAULT_IMG_Q) -> str:
    """由片源 URL 推导该条目主海报的缩放 URL。

    src 形如 http://<jf>/Videos/<srcId>/stream.mkv?static=true&api_key=<token>
    （dvplay packURL 的 src 约定）。图片端点是 /Items/<itemId>/Images/
    Primary，授权用 src 里的 api_key —— 不碰 tag：tag 会随重新刮削变化，
    带旧 tag 的图片 URL 会 404，而 api_key 不过期前永远指向当前主图。

    格式显式要 jpeg：Jellyfin 默认跟随原图格式，而 _send_poster 的
    Content-Type 写死 image/jpeg，万一上游是 png 就会张冠李戴。

    height=None（默认）只传 width：Jellyfin 按宽度等比缩放、不裁，客户端
    看到的就是"同一张图变小了"。传了 height 则 width/height 一起给——
    Jellyfin 会裁成正好 width x height 的方图（实测 16:9 剧照 + height=900
    出来是 600x900），适合统一 2:3 卡片的墙；全屏背景图传大一点的宽高。
    """
    if check_item_id(item_id):
        raise ValueError("bad item id")
    parts = urlsplit(src)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("src scheme/host missing")
    query = parse_qs(parts.query, keep_blank_values=True)
    token = (query.get("api_key") or [""])[0]
    if not token:
        raise ValueError("src 缺 api_key")
    if not (IMG_W_LIMITS[0] <= width <= IMG_W_LIMITS[1]):
        raise ValueError("width out of range")
    if height is not None and not (IMG_H_LIMITS[0] <= height <= IMG_H_LIMITS[1]):
        raise ValueError("height out of range")
    if not (IMG_Q_LIMITS[0] <= quality <= IMG_Q_LIMITS[1]):
        raise ValueError("quality out of range")
    params = {
        "width": str(width),
        "quality": str(quality),
        "format": "jpeg",
        "api_key": token,
    }
    if height is not None:
        params["height"] = str(height)
    return "%s://%s/Items/%s/Images/Primary?%s" % (
        parts.scheme, parts.netloc, item_id, urlencode(params))


def img_cache_path(posters_dir: Path, item_id: str, width: int = DEFAULT_IMG_W,
                   height: int | None = DEFAULT_IMG_H,
                   quality: int = DEFAULT_IMG_Q) -> Path:
    """代理产物的落点：_posters/img/<id>_600w_q88.jpg。

    带 height 时是 <id>_600x900_q88.jpg（裁好的方图），不带时是
    <id>_600w_q88.jpg（等比不裁）——两种形态不同名，不会互相污染。文件名
    由校验过的 id 与整数尺寸拼成，天然爬不出去；调用方仍按
    serve._jf_poster 的老规矩做 resolve+relative_to 双保险。
    """
    if check_item_id(item_id):
        raise ValueError("bad item id")
    if height is None:
        name = "%s_%dw_q%d.jpg" % (item_id, width, quality)
    else:
        name = "%s_%dx%d_q%d.jpg" % (item_id, width, height, quality)
    return posters_dir / IMG_CACHE_SUBDIR / name


def img_size_params(width, height, quality) -> tuple[int, int | None, int]:
    """把请求里的 w/h/q 收敛成合法整数；h 缺省或为空 = 不裁。

    不合法一律抛 ValueError：猜大猜小都会让 Jellyfin 白做一次缩放，而墙上
    68 个请求一起猜就是 68 次白工。
    """
    def _one(raw, limits, name, allow_none=False):
        if allow_none and (raw is None or raw == ""):
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError("bad " + name) from None
        if not limits[0] <= value <= limits[1]:
            raise ValueError(name + " out of range")
        return value

    return (_one(width, IMG_W_LIMITS, "w"),
            _one(height, IMG_H_LIMITS, "h", allow_none=True),
            _one(quality, IMG_Q_LIMITS, "q"))


# ── 抽帧兜底：候选时间点与画质评分 ──────────────────────────────────────

def frame_candidates(duration: float) -> list[float]:
    """按片长给抽帧候选时间点（秒）。

    长片（>30s）取 12/20/30/45/60% 五个点：12% 避片头黑场/台标（v34 现场
    教训），后面几个点是给"12% 恰好是黑场/转场"留的退路。旧代码只有
    12%/35% 两点，且 35% 只在 >60s 时存在。
    短片（<=30s，现场 iw3 只 2s）只抽第 0 帧：老代码 seek 固定 2.0s 正好
    EOF，ffmpeg rc=0 但一帧不产，海报永远抽不出来。
    """
    if duration <= 30.0:
        return [0.0]
    fracs = (0.12, 0.20, 0.30, 0.45, 0.60)
    return [duration * f for f in fracs]


_STAT_MARK = "lavfi.signalstats."


def parse_signalstats(text: str) -> dict[str, float]:
    """从 ffmpeg metadata=print 的输出里抠 signalstats 统计值。

    行的形状是 "[Parsed_metadata_1 @ 0x...] lavfi.signalstats.YAVG=117.3"。
    只认带 marker 且 key=value 形状的行，其它一律忽略——同一段 stdout 里
    还混着 banner 之类的噪音。
    """
    out: dict[str, float] = {}
    for line in (text or "").splitlines():
        idx = line.find(_STAT_MARK)
        if idx < 0:
            continue
        kv = line[idx + len(_STAT_MARK):].strip()
        if "=" not in kv:
            continue
        key, _, value = kv.partition("=")
        try:
            out[key.strip()] = float(value.strip())
        except ValueError:
            continue
    return out


#: 亮度均值安全区（limited range 0~235）：低于 20 是死黑帧，高于 235 是死白。
_YAVG_MIN, _YAVG_MAX = 20.0, 235.0
#: 动态范围下限：YMAX-YMIN 小于这个数是纯平帧（纯色块/全黑里的半点灰）。
_DR_MIN = 16.0
#: 一帧好到可以提前收工（不再试后面的候选点）的分数。
GOOD_ENOUGH = 90.0


def frame_score(stats: dict[str, float]) -> float:
    """一帧当海报的适配度；<0 = 不可用（死黑/死白/纯平/没量到）。

    评分项（signalstats，limited range）：
    - 硬门槛：YAVG 在 20~235、YMAX-YMIN >= 16。死黑帧与纯平帧正是旧
      "JPEG >= 4000B" heuristic 的两拍漏网——台标帧有字形，体积不小但
      画面死板；iw3 那种每帧全同的片子则本来就没有"更好的一帧"（靠
      调用方的保底逻辑照样出图）。
    - 排序分：动态范围 + 2x彩度 - 偏离中间调的惩罚。中间调优先是因为
      过暗过曝的帧在墙上小尺寸下就是一坨；彩度加分让风景片/动画片
      优先于灰度文档帧。
    """
    yavg = stats.get("YAVG")
    ymin = stats.get("YMIN")
    ymax = stats.get("YMAX")
    if yavg is None or ymin is None or ymax is None:
        return -1.0
    if yavg < _YAVG_MIN or yavg > _YAVG_MAX:
        return -1.0
    dr = ymax - ymin
    if dr < _DR_MIN:
        return -1.0
    satavg = stats.get("SATAVG", 0.0)
    return dr + 2.0 * satavg - abs(yavg - 120.0) * 0.5
