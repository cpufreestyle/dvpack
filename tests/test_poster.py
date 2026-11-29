"""dvpack.poster：海报墙供给链的纯函数测试。

被测对象分两摊：一摊是 URL/缓存路径这类"拼错一个字符整面墙就白拉"的
几何题（resized_image_url / img_cache_path / img_size_params）；另一摊是
抽帧兜底的选帧逻辑（frame_candidates / parse_signalstats / frame_score）
——它替掉的是"JPEG >= 4000B 就算不黑"的粗判据，判反了的表现是墙上顶着
一张死黑/台标帧，比没有海报更难发现。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dvpack.poster import (
    DEFAULT_IMG_H,
    DEFAULT_IMG_Q,
    DEFAULT_IMG_W,
    GOOD_ENOUGH,
    IMG_CACHE_SUBDIR,
    check_item_id,
    frame_candidates,
    frame_score,
    img_cache_path,
    img_size_params,
    parse_signalstats,
    resized_image_url,
)

SRC = "http://192.168.1.68:8096/Videos/534f99a1/stream.mkv?static=true&api_key=deadbeef"
ITEM = "534f99a1b2c3d4e5f60718293a4b5c6d"


# ── resized_image_url ──────────────────────────────────────────────────
class TestResizedImageUrl:
    def test_builds_scaled_primary_image_url(self):
        url = resized_image_url(ITEM, SRC)
        assert url.startswith("http://192.168.1.68:8096/Items/%s/Images/Primary?" % ITEM)
        # 缩放三件套 + 显式 jpeg（上游默认跟随原图格式，可能是 png）
        assert "width=600" in url
        assert "quality=88" in url
        assert "format=jpeg" in url

    def test_default_does_not_crop(self):
        """默认只按宽度等比缩放：不裁就不会改变客户端今天看到的画面。"""
        url = resized_image_url(ITEM, SRC)
        assert "height=" not in url
        assert "fillWidth" not in url and "fillHeight" not in url

    def test_height_makes_jellyfin_crop_a_square(self):
        """传了 height 就是请 Jellyfin 裁方图（统一 2:3 卡片的墙用）。"""
        url = resized_image_url(ITEM, SRC, 600, 900)
        assert "width=600" in url and "height=900" in url

    def test_explicit_none_height_means_no_crop(self):
        url = resized_image_url(ITEM, SRC, 600, None, 88)
        assert "height=" not in url

    def test_token_is_inherited_from_src(self):
        url = resized_image_url(ITEM, SRC)
        assert "api_key=deadbeef" in url

    def test_custom_size_and_quality(self):
        url = resized_image_url(ITEM, SRC, 320, 480, 70)
        assert "width=320" in url
        assert "height=480" in url
        assert "quality=70" in url

    def test_width_only_custom_size(self):
        url = resized_image_url(ITEM, SRC, 1920, None, 90)
        assert "width=1920" in url and "quality=90" in url
        assert "height=" not in url

    def test_ignores_stale_image_tag_in_src(self):
        """src 里带不带 tag 都不影响：图片端点按 item id 取当前主图。"""
        url = resized_image_url(ITEM, SRC + "&tag=abc123")
        assert "/Images/Primary?" in url
        assert "tag=" not in url

    def test_https_scheme_is_kept(self):
        url = resized_image_url(ITEM, SRC.replace("http://", "https://"))
        assert url.startswith("https://192.168.1.68:8096/Items/")

    @pytest.mark.parametrize("bad", ["", "..", "...", "a/../b", "x" * 65, "id with space"])
    def test_rejects_bad_item_id(self, bad):
        with pytest.raises(ValueError):
            resized_image_url(bad, SRC)

    @pytest.mark.parametrize("bad", [
        "http://192.168.1.68:8096/Videos/534f/stream.mkv?static=true",  # 无 api_key
        "ftp://192.168.1.68:8096/Videos/534f/stream.mkv?api_key=t",
        "/Videos/534f/stream.mkv?api_key=t",
        "http:///Videos/534f/stream.mkv?api_key=t",
    ])
    def test_rejects_bad_src(self, bad):
        with pytest.raises(ValueError):
            resized_image_url(ITEM, bad)

    @pytest.mark.parametrize("kwargs", [
        {"width": 32}, {"width": 4096}, {"height": 32}, {"height": 4096},
        {"quality": 10}, {"quality": 101},
    ])
    def test_rejects_out_of_range_size(self, kwargs):
        with pytest.raises(ValueError):
            resized_image_url(ITEM, SRC, **kwargs)

    def test_none_height_is_not_out_of_range(self):
        assert resized_image_url(ITEM, SRC, 600, None)  # 不传 height 合法


# ── img_cache_path ─────────────────────────────────────────────────────
class TestImgCachePath:
    def test_path_shape(self, tmp_path: Path):
        dest = img_cache_path(tmp_path, ITEM)
        assert dest == tmp_path / IMG_CACHE_SUBDIR / (ITEM + "_600w_q88.jpg")

    def test_one_file_per_size_combo(self, tmp_path: Path):
        a = img_cache_path(tmp_path, ITEM, 600, 900, 88)
        b = img_cache_path(tmp_path, ITEM, 320, 480, 70)
        c = img_cache_path(tmp_path, ITEM, 320, None, 70)
        assert len({a, b, c}) == 3  # 换尺寸不互相污染

    def test_cropped_and_uncropped_variants_do_not_collide(self, tmp_path: Path):
        """同宽度下裁与不裁是两种形态，必须不同名（否则互相覆盖）。"""
        assert img_cache_path(tmp_path, ITEM, 600, None) != \
            img_cache_path(tmp_path, ITEM, 600, 900)

    def test_defaults_match_constants(self, tmp_path: Path):
        dest = img_cache_path(tmp_path, ITEM)
        assert ("_%dw_q%d.jpg" % (DEFAULT_IMG_W, DEFAULT_IMG_Q)) in dest.name

    @pytest.mark.parametrize("bad", ["", "..", "...", "a/b", "x" * 65])
    def test_rejects_bad_item_id(self, tmp_path: Path, bad):
        with pytest.raises(ValueError):
            img_cache_path(tmp_path, bad)

    def test_filename_cannot_escape_the_cache_dir(self, tmp_path: Path):
        """id 过校验后文件名仍必须停在 img/ 一级（防 .. 穿墙）。"""
        dest = img_cache_path(tmp_path, ITEM)
        assert dest.parent == tmp_path / IMG_CACHE_SUBDIR


# ── img_size_params ────────────────────────────────────────────────────
class TestImgSizeParams:
    def test_defaults_pass_through(self):
        assert img_size_params(600, 900, 88) == (600, 900, 88)

    def test_string_params_are_coerced(self):
        assert img_size_params("320", "480", "70") == (320, 480, 70)

    def test_missing_height_means_no_crop(self):
        assert img_size_params(600, None, 88) == (600, None, 88)
        assert img_size_params(600, "", 88) == (600, None, 88)

    @pytest.mark.parametrize("args", [
        (32, 900, 88), (600, 32, 88), (600, 900, 10),
        (4096, 900, 88), (600, 4096, 88), (600, 900, 101),
        ("abc", 900, 88), (None, 900, 88),
    ])
    def test_rejects_bad_params(self, args):
        with pytest.raises(ValueError):
            img_size_params(*args)

    def test_boundary_values_are_allowed(self):
        assert img_size_params(64, 64, 30) == (64, 64, 30)
        assert img_size_params(2048, 2048, 100) == (2048, 2048, 100)


# ── frame_candidates ───────────────────────────────────────────────────
class TestFrameCandidates:
    def test_short_video_only_first_frame(self):
        """现场 iw3 只 2s：老代码 seek 固定 2.0s 正好 EOF，一帧不产。"""
        assert frame_candidates(2.0) == [0.0]
        assert frame_candidates(0.0) == [0.0]
        assert frame_candidates(-1.0) == [0.0]

    def test_long_video_gets_five_points(self):
        cands = frame_candidates(6000.0)
        assert len(cands) == 5
        assert cands == [720.0, 1200.0, 1800.0, 2700.0, 3600.0]

    def test_first_candidate_avoids_the_head(self):
        """12% 起抽是 v34 现场教训：片头黑场/台标不能当海报。"""
        cands = frame_candidates(1000.0)
        assert cands[0] == 120.0

    def test_points_are_inside_the_duration_and_ordered(self):
        for duration in (31.0, 90.0, 300.0, 7200.0):
            cands = frame_candidates(duration)
            assert cands == sorted(cands)
            assert all(0.0 <= c < duration for c in cands)

    def test_thirty_seconds_is_short(self):
        assert frame_candidates(30.0) == [0.0]


# ── parse_signalstats ──────────────────────────────────────────────────
_STATS_TEXT = """ffmpeg version N-126636-g1ef0d9d701-20260918 Copyright (c) 2000-2026
  built with gcc 16.2.0
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'src.mp4':
  Duration: 00:02:00.00, start: 0.000000, bitrate: 5000 kb/s
    Stream #0:0(eng): Video: h264 (High), yuv420p, 1920x1080
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.YMIN=17
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.YLOW=41
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.YAVG=122.338
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.YHIGH=210
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.YMAX=244
[Parsed_metadata_1 @ 0x7f9] lavfi.signalstats.SATAVG=106.87
frame=    1 fps=0.0 q=4.0 Lsize=N/A time=00:00:01.44 bitrate=N/A
video:21244kB audio:0kB subtitle:0kB
"""


class TestParseSignalstats:
    def test_picks_only_marker_lines(self):
        stats = parse_signalstats(_STATS_TEXT)
        assert stats["YMIN"] == 17.0
        assert stats["YAVG"] == pytest.approx(122.338)
        assert stats["YMAX"] == 244.0
        assert stats["SATAVG"] == pytest.approx(106.87)

    def test_banner_and_progress_lines_are_ignored(self):
        stats = parse_signalstats(_STATS_TEXT)
        assert "Duration" not in stats
        assert "frame" not in stats
        assert len(stats) == 6

    def test_empty_text(self):
        assert parse_signalstats("") == {}
        assert parse_signalstats(None) == {}

    def test_non_numeric_values_are_skipped(self):
        text = "[Parsed_metadata_1 @ 0x1] lavfi.signalstats.YAVG=notanumber\n"
        assert parse_signalstats(text) == {}


# ── frame_score ────────────────────────────────────────────────────────
class TestFrameScore:
    GOOD = {"YAVG": 122.0, "YMIN": 17.0, "YMAX": 244.0, "SATAVG": 106.0}

    def test_good_frame_scores_high(self):
        assert frame_score(self.GOOD) >= GOOD_ENOUGH

    def test_missing_stats_is_unusable(self):
        assert frame_score({}) == -1.0
        assert frame_score({"YAVG": 120.0}) == -1.0

    def test_dead_black_frame_is_rejected(self):
        """死黑帧正是老体积判据的漏网——JPEG 再小也不该当海报。"""
        assert frame_score({"YAVG": 12.0, "YMIN": 0.0, "YMAX": 30.0}) == -1.0

    def test_dead_white_frame_is_rejected(self):
        assert frame_score({"YAVG": 250.0, "YMIN": 200.0, "YMAX": 255.0}) == -1.0

    def test_flat_frame_is_rejected(self):
        """纯色块（iw3 抽帧产物）：动态范围不够，没有"更好的一帧"。"""
        assert frame_score({"YAVG": 128.0, "YMIN": 127.0, "YMAX": 129.0}) == -1.0

    def test_more_dynamic_range_scores_higher(self):
        flat = {"YAVG": 120.0, "YMIN": 90.0, "YMAX": 150.0}
        rich = {"YAVG": 120.0, "YMIN": 10.0, "YMAX": 230.0}
        assert frame_score(rich) > frame_score(flat)

    def test_midtones_beat_extremes(self):
        mid = {"YAVG": 120.0, "YMIN": 20.0, "YMAX": 220.0}
        dark = {"YAVG": 40.0, "YMIN": 20.0, "YMAX": 220.0}
        assert frame_score(mid) > frame_score(dark)

    def test_saturation_adds_to_the_score(self):
        gray = {"YAVG": 120.0, "YMIN": 20.0, "YMAX": 220.0, "SATAVG": 5.0}
        vivid = {"YAVG": 120.0, "YMIN": 20.0, "YMAX": 220.0, "SATAVG": 120.0}
        assert frame_score(vivid) > frame_score(gray)


# ── check_item_id ──────────────────────────────────────────────────────
class TestCheckItemId:
    @pytest.mark.parametrize("ok", ["a", "534f99a1b2c3d4e5f60718293a4b5c6d", "x.y-z_1"])
    def test_accepts_sane_ids(self, ok):
        assert check_item_id(ok) is None

    @pytest.mark.parametrize("bad", ["", ".", "..", "...", "a/../b", "x" * 65, "a b"])
    def test_rejects_traversal_and_junk(self, bad):
        assert check_item_id(bad) is not None
