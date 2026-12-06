"""原生播放器链路（dvpack.native）的离线测试。

JSON 样本沿用 tests/test_probe.py 的做法：真实 ffprobe 输出结构，不打 ffmpeg。
`remux_native` 用假 subprocess 驱动，专门锁两类曾经真跑挂过的行为：
  · 命令必须写临时名，且 `.part` 要夹在后缀之前（`x.mp4.part` 会让 mp4 muxer 拒开）；
  · 复检不过必须删掉产物，不能留一个看着像成片的东西进片库。
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from dvpack import native
from dvpack.probe import parse_probe_json

VIDEO_P5 = {
    "index": 0,
    "codec_type": "video",
    "codec_name": "hevc",
    "profile": "Main 10",
    "width": 3840,
    "height": 2160,
    "bit_depth": 10,
    "color_range": "tv",
    "color_space": "bt2020nc",
    "color_transfer": "smpte2084",
    "color_primaries": "bt2020",
    "avg_frame_rate": "50/1",
    "r_frame_rate": "50/1",
    "side_data_list": [
        {
            "side_data_type": "DOVI configuration record",
            "dv_version_major": 1,
            "dv_version_minor": 0,
            "dv_profile": 5,
            "dv_level": 7,
            "rpu_present_flag": 1,
            "el_present_flag": 0,
            "bl_present_flag": 1,
            "dv_bl_signal_compatibility_id": 0,
            "dv_md_compression": "none",
        }
    ],
}

DOVI = VIDEO_P5["side_data_list"][0]


def source(*, fmt="mov,mp4,m4a,3gp,3g2,mj2", **video_overrides) -> "native.SourceInfo":
    video = copy.deepcopy(VIDEO_P5)
    for key, value in video_overrides.items():
        if value is None:
            video.pop(key, None)
            if key == "side_data_list":
                video["side_data_list"] = []
        else:
            video[key] = value
    streams = [video, {"index": 1, "codec_type": "audio", "codec_name": "eac3"}]
    return parse_probe_json(
        {"streams": streams, "format": {"format_name": fmt, "duration": "30.0", "size": "54940651"}},
        Path("/movie/f.mp4"),
    )


def test_conformant_mp4_is_ok():
    verdict = native.classify(source(), "dvcC", "dvh1")
    assert verdict.action == native.ACTION_OK
    assert verdict.signalling == "dvh1+dvcC"


def test_full_range_mkv_needs_fix_and_says_why():
    verdict = native.classify(source(fmt="matroska,webm", color_range="pc"), "", "")
    assert verdict.action == native.ACTION_FIX
    joined = " ".join(verdict.reasons)
    assert "容器" in joined and "color_range=pc" in joined


def test_missing_color_trio_needs_fix():
    verdict = native.classify(
        source(color_primaries="unknown", color_transfer="unknown", color_space="unknown"),
        "dvcC",
        "dvh1",
    )
    assert verdict.action == native.ACTION_FIX
    assert any("色彩三件套" in r for r in verdict.reasons)


def test_wrong_sample_entry_or_dv_box_needs_fix():
    assert any("sample entry" in r for r in native.classify(source(), "dvcC", "hev1").reasons)
    assert any("dvcC" in r for r in native.classify(source(), "dvvC", "dvh1").reasons)


def test_plain_hdr10_is_skipped_not_fixed():
    verdict = native.classify(source(side_data_list=None), "", "hev1")
    assert verdict.action == native.ACTION_SKIP
    assert "不是杜比视界" in verdict.reasons[0]


def test_dvh1_without_record_is_fixable_not_skipped():
    """被 naive ffmpeg copy 洗过的形态：fourcc 还在、DOVI record 没了，不能当非 DV 跳过。"""
    verdict = native.classify(source(side_data_list=None), "", "dvh1")
    assert verdict.action == native.ACTION_FIX
    assert "dvcC 丢失" in verdict.reasons[0]


def test_dual_layer_and_unknown_profile_are_skipped():
    dual = copy.deepcopy(DOVI)
    dual["el_present_flag"] = 1
    p8 = copy.deepcopy(DOVI)
    p8.update({"dv_profile": 8, "dv_bl_signal_compatibility_id": 1})
    odd = copy.deepcopy(DOVI)
    odd["dv_profile"] = 7
    assert native.classify(source(side_data_list=[dual]), "dvcC", "dvh1").action == native.ACTION_SKIP
    assert native.classify(source(side_data_list=[odd]), "dvcC", "dvh1").action == native.ACTION_SKIP
    verdict8 = native.classify(source(side_data_list=[p8]), "dvcC", "dvh1")
    assert verdict8.action == native.ACTION_FIX
    assert any("Profile 8" in r for r in verdict8.reasons)


def test_no_rpu_is_skipped():
    no_rpu = copy.deepcopy(DOVI)
    no_rpu["rpu_present_flag"] = 0
    assert native.classify(source(side_data_list=[no_rpu]), "dvcC", "dvh1").action == native.ACTION_SKIP


def test_non_hevc_is_skipped():
    assert native.classify(source(codec_name="av1"), "dvcC", "dvh1").action == native.ACTION_SKIP


# --------------------------------------------------------------------------- 命令组装


def test_native_command_carries_verified_signalling():
    cmd = native.native_command(Path("/a/b.mkv"), Path("/o/b-dv.mp4"), source(fmt="matroska,webm"))
    text = " ".join(cmd)
    assert "-c copy" in text, "原生口径只搬码流，重编码会毁掉 RPU"
    assert "-tag:v dvh1 -strict unofficial" in text
    for flag in ("-color_range tv", "-color_primaries bt2020", "-color_trc smpte2084", "-colorspace bt2020nc"):
        assert flag in text, f"原生口径要显式签满色彩三件套 + limited：缺 {flag}"
    assert "-map 0:v:0 -map 0:a?" in text, "只搬第 1 路视频（封面 mjpeg 不能一起搬），音轨全搬（多音轨不丢内容）"
    # MKV 源要注入参数集 + 重写 SPS VUI 的 range 位
    assert "hevc_mp4toannexb" in text and "extract_extradata" in text
    assert "hevc_metadata=video_full_range_flag=0:colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9" in text


def test_native_command_skips_annexb_chain_for_mp4_source():
    cmd = " ".join(native.native_command(Path("/a/b.mp4"), Path("/o/b-dv.mp4"), source()))
    assert "hevc_mp4toannexb" not in cmd, "MP4 源自带参数集，无谓改写会白搬一遍"
    assert "hevc_metadata=" in cmd


def _source_with_subs(codecs: list[str]) -> "native.SourceInfo":
    """构造带字幕流的 SourceInfo（codec 决定 is_text）。"""
    streams = [
        copy.deepcopy(VIDEO_P5),
        {"index": 1, "codec_type": "audio", "codec_name": "eac3"},
    ]
    for i, codec in enumerate(codecs, start=2):
        streams.append({"index": i, "codec_type": "subtitle", "codec_name": codec})
    return parse_probe_json(
        {"streams": streams, "format": {"format_name": "matroska,webm", "duration": "30.0", "size": "123"}},
        Path("/movie/f.mkv"),
    )


def test_text_subtitles_are_carried_as_mov_text():
    cmd = " ".join(native.native_command(Path("/a/b.mkv"), Path("/o/b-dv.mp4"), _source_with_subs(["subrip"])))
    assert "-map 0:s?" in cmd, "文本字幕要一起搬，替原片时不能把字幕丢了"
    assert "-c:s mov_text" in cmd, "MP4 里文本字幕只能是 mov_text"
    assert "-map 0:a?" in cmd


def test_image_subtitles_are_not_carried():
    """pgssub/dvdsub 是图像，MP4 装不下——不能 map，否则 ffmpeg 直接报错。"""
    cmd = " ".join(native.native_command(Path("/a/b.mkv"), Path("/o/b-dv.mp4"), _source_with_subs(["hdmv_pgs_subtitle"])))
    assert "-map 0:s?" not in cmd, "图像字幕不能进 MP4"
    assert "-c:s mov_text" not in cmd


def test_mirror_target_keeps_library_layout():
    root = Path("/nas/movie2")
    dst = native.mirror_target(root / "山/1080p.mkv", root, Path("/out"), "-dv")
    assert dst == Path("/out/山/1080p-dv.mp4"), "目录层级要保持，媒体中心/刮削才认得"


def test_iter_media_skips_hidden_and_underscore_dirs(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "_subs").mkdir()
    (tmp_path / ".cache").mkdir()
    (tmp_path / "a" / "movie.mkv").write_bytes(b"x")
    (tmp_path / "a" / "note.txt").write_text("x")
    (tmp_path / "_subs" / "srt.mkv").write_bytes(b"x")
    (tmp_path / ".cache" / "c.mp4").write_bytes(b"x")
    found = [p.relative_to(tmp_path).as_posix() for p in native.iter_media([tmp_path])]
    assert found == ["a/movie.mkv"]


def test_summarize_counts_and_size():
    rows = [
        native.AuditRow("a", native.ACTION_FIX, "matroska", "pc/x/y/z", "P5", "", "容器", 1024),
        native.AuditRow("b", native.ACTION_OK, "mp4", "tv/x/y/z", "P5", "dvh1+dvcC", "", 1024),
        native.AuditRow("c", native.ACTION_SKIP, "mp4", "", "", "", "非 DV", 1024),
    ]
    text = native.summarize(rows)
    assert "共 3 个文件" in text and "fix=1" in text and "ok=1" in text and "skip=1" in text


# --------------------------------------------------------------------------- 落盘行为


class _Proc:
    def __init__(self, returncode=0, stderr=""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = ""


def _stub_run(monkeypatch, *, returncode=0, stderr=""):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if returncode == 0:
            Path(argv[-1]).write_bytes(_faststart_mp4())
        return _Proc(returncode, stderr)

    monkeypatch.setattr(native.subprocess, "run", fake_run)
    return calls


def _faststart_mp4() -> bytes:
    """造一个 moov 在 mdat 之前的最小 MP4（faststart 形态）。

    产物复检会独立坐实 moov 位置，假产物必须长得像真产物，
    否则测试锁的就不是真实行为（2026-11-29 加 faststart 复检时踩到）。
    """
    def box(kind: bytes, size: int) -> bytes:
        return size.to_bytes(4, "big") + kind + b"\0" * (size - 8)

    return box(b"ftyp", 16) + box(b"moov", 24) + box(b"mdat", 16)


def _stub_verdict_ok(monkeypatch):
    monkeypatch.setattr(
        native,
        "inspect",
        lambda p: native.NativeVerdict(
            native.ACTION_OK, container="mov,mp4", colour="tv/bt2020/smpte2084/bt2020nc",
            dovi="P5", signalling="dvh1+dvcC",
        ),
    )
    monkeypatch.setattr(native, "_rpu_bytes", lambda p: 1234)


def test_remux_native_writes_temp_name_then_renames(tmp_path, monkeypatch):
    """回归：命令必须写临时名（否则复检读的是半成品），且 `.part` 要在扩展名之前。"""
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    _stub_verdict_ok(monkeypatch)
    calls = _stub_run(monkeypatch)
    dst = tmp_path / "out" / "m-dv.mp4"

    res = native.remux_native(tmp_path / "m.mkv", dst)

    assert res.status == "fixed"
    assert dst.read_bytes() == _faststart_mp4()
    assert Path(calls[0][-1]).name == "m-dv.part.mp4"
    assert not list(tmp_path.rglob("*.part*")), "临时名要收干净"


def test_remux_native_discards_output_when_verify_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    monkeypatch.setattr(
        native,
        "inspect",
        lambda p: native.NativeVerdict(
            native.ACTION_FIX, ("容器里没有 DOVI configuration record",), signalling="dvh1+（无 dvC）"
        ),
    )
    _stub_run(monkeypatch)
    dst = tmp_path / "out" / "m-dv.mp4"

    res = native.remux_native(tmp_path / "m.mkv", dst)

    assert res.status == "verify-fail"
    assert not dst.exists(), "复检不过不能留成片进片库"
    assert not list(tmp_path.rglob("*.part*"))


def test_remux_native_reports_ffmpeg_failure_without_touching_old_output(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    _stub_verdict_ok(monkeypatch)
    _stub_run(monkeypatch, returncode=1, stderr="Invalid argument")
    dst = tmp_path / "out" / "m-dv.mp4"
    dst.parent.mkdir(parents=True)
    dst.write_bytes(b"previous")

    res = native.remux_native(tmp_path / "m.mkv", dst, force=True)

    assert res.status == "failed"
    assert "Invalid argument" in res.detail
    assert dst.read_bytes() == b"previous"


def test_remux_native_refuses_existing_output_without_force(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    calls = _stub_run(monkeypatch)
    dst = tmp_path / "out" / "m-dv.mp4"
    dst.parent.mkdir(parents=True)
    dst.write_bytes(b"keep me")

    res = native.remux_native(tmp_path / "m.mkv", dst)

    assert res.status == "exists"
    assert calls == [] and dst.read_bytes() == b"keep me"


def test_remux_native_dry_run_prints_command_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    res = native.remux_native(tmp_path / "m.mkv", tmp_path / "out" / "m-dv.mp4", dry_run=True)
    assert res.status == "dry-run"
    assert "-tag:v dvh1" in res.detail
    assert not (tmp_path / "out").exists()


# --------------------------------------------------------------------------- 断点续播（faststart）


def test_native_command_requests_faststart():
    """moov 必须前置：索引在文件尾的话媒体中心没法 seek，进度条拖不动。"""
    cmd = " ".join(native.native_command(Path("/a/b.mkv"), Path("/o/b-dv.mp4"), source(fmt="matroska,webm")))
    assert "-movflags +faststart" in cmd


def test_classify_flags_moov_after_mdat_as_fix():
    verdict = native.classify(source(), "dvcC", "dvh1", moov_front=False)
    assert verdict.action == native.ACTION_FIX
    assert any("moov" in r for r in verdict.reasons), verdict.reasons


def test_classify_accepts_moov_front():
    assert native.classify(source(), "dvcC", "dvh1", moov_front=True).action == native.ACTION_OK


def test_classify_ignores_unknown_moov_position():
    """判不出来（None）不等于不满足——不能因为读不到布局就判 fix。"""
    assert native.classify(source(), "dvcC", "dvh1", moov_front=None).action == native.ACTION_OK


def test_moov_is_front_reads_top_level_layout(tmp_path):
    def box(kind: bytes, size: int) -> bytes:
        return size.to_bytes(4, "big") + kind + b"\0" * (size - 8)

    front = tmp_path / "front.mp4"
    front.write_bytes(box(b"ftyp", 16) + box(b"moov", 24) + box(b"mdat", 16))
    back = tmp_path / "back.mp4"
    back.write_bytes(box(b"ftyp", 16) + box(b"mdat", 16) + box(b"moov", 24))
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"not a box at all")

    assert native.moov_is_front(front) is True
    assert native.moov_is_front(back) is False
    assert native.moov_is_front(junk) is None


def test_remux_native_discards_output_when_moov_not_front(tmp_path, monkeypatch):
    """复检独立坐实 moov 位置：索引在尾的产物一律删掉，不进片库。"""
    monkeypatch.setattr(native, "probe", lambda p: source(fmt="matroska,webm"))
    _stub_verdict_ok(monkeypatch)

    def box(kind: bytes, size: int) -> bytes:
        return size.to_bytes(4, "big") + kind + b"\0" * (size - 8)

    def fake_run(argv, **kwargs):
        Path(argv[-1]).write_bytes(box(b"ftyp", 16) + box(b"mdat", 16) + box(b"moov", 24))
        return _Proc(0, "")

    monkeypatch.setattr(native.subprocess, "run", fake_run)
    dst = tmp_path / "out" / "m-dv.mp4"

    res = native.remux_native(tmp_path / "m.mkv", dst)

    assert res.status == "verify-fail"
    assert not dst.exists(), "不能 seek 的产物不能进片库"
    assert not list(tmp_path.rglob("*.part*"))


# --------------------------------------------------------------------------- 整批空间预检


def _rows(*sizes: int) -> list:
    return [
        native.AuditRow(f"f{i}", native.ACTION_FIX, "mkv", "pc/x/y/z", "P5", "", "容器", size)
        for i, size in enumerate(sizes)
    ]


def test_plan_space_counts_only_fix_rows(monkeypatch, tmp_path):
    """只有待修的片子要出产物；ok/skip 的不占空间。"""
    monkeypatch.setattr(native, "_free_bytes", lambda p: 100 * 1024**3)
    rows = _rows(10 * 1024**3, 20 * 1024**3)
    rows.append(native.AuditRow("ok", native.ACTION_OK, "mp4", "", "", "", "", 99 * 1024**3))

    plan = native.plan_space(rows, tmp_path, reserve_bytes=2 * 1024**3)

    assert plan.fix_count == 2
    assert plan.need_bytes == 30 * 1024**3, "ok 的片子不出产物，不该计入"
    assert plan.enough is True


def test_plan_space_detects_shortfall(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "_free_bytes", lambda p: 5 * 1024**3)
    rows = _rows(10 * 1024**3, 20 * 1024**3)

    plan = native.plan_space(rows, tmp_path, reserve_bytes=2 * 1024**3)

    assert plan.enough is False
    assert plan.required_bytes == 32 * 1024**3
    assert plan.shortfall_bytes == 27 * 1024**3


def test_plan_space_respects_limit(monkeypatch, tmp_path):
    """--limit 就是「只出前 N 部」，预算按实际要出的量算，别报个吓人的缺 2TB。"""
    monkeypatch.setattr(native, "_free_bytes", lambda p: 100 * 1024**3)
    rows = _rows(50 * 1024**3, 60 * 1024**3, 70 * 1024**3)

    plan = native.plan_space(rows, tmp_path, reserve_bytes=2 * 1024**3, limit=2)

    assert plan.fix_count == 2
    assert plan.need_bytes == 110 * 1024**3
    assert plan.limited is True
    assert "--limit" in plan.describe(tmp_path) or "前 N 部" in plan.describe(tmp_path)


def test_plan_space_not_limited_when_limit_exceeds_files(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "_free_bytes", lambda p: 100 * 1024**3)
    rows = _rows(10 * 1024**3)

    plan = native.plan_space(rows, tmp_path, reserve_bytes=0, limit=5)

    assert plan.limited is False, "limit 比文件数还大时不该标成被截断"
    assert plan.need_bytes == 10 * 1024**3


def test_space_plan_describe_states_gap(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "_free_bytes", lambda p: 5 * 1024**3)
    text = native.plan_space(_rows(20 * 1024**3), tmp_path, reserve_bytes=2 * 1024**3).describe(tmp_path)
    assert "缺 17.0GB" in text, text
    assert "整批装不下" in text


def test_run_refuses_to_start_when_space_is_short(monkeypatch, tmp_path, capsys):
    """空间不够就不开跑：跑一半停批比事先说清楚难看得多。"""
    monkeypatch.setattr(native, "audit_row", lambda p: native.AuditRow(
        str(p), native.ACTION_FIX, "mkv", "pc/x/y/z", "P5", "", "容器", 20 * 1024**3))
    monkeypatch.setattr(native, "_free_bytes", lambda p: 5 * 1024**3)
    monkeypatch.setattr(native, "remux_native", lambda *a, **k: pytest.fail("空间不够时不该开始出片"))
    src = tmp_path / "m.mkv"
    src.write_bytes(b"x")

    class Args:
        paths = [src]
        csv = None
        out = tmp_path / "out"
        suffix = "-dv"
        force = False
        dry_run = False
        limit = 0
        no_rpu_check = True
        reserve = 2.0

    code = native.run_from_args(Args(), fix=True)

    assert code == 1
    out = capsys.readouterr()
    # 走 stdout：它是正常流程反馈，走 stderr 会因缓冲差异插到别处、输出顺序乱掉
    assert "空间不足，不开跑" in out.out
    assert not (tmp_path / "out").exists(), "空间不够时不该建产物目录"


def test_run_proceeds_when_space_is_sufficient(monkeypatch, tmp_path):
    monkeypatch.setattr(native, "audit_row", lambda p: native.AuditRow(
        str(p), native.ACTION_FIX, "mkv", "pc/x/y/z", "P5", "", "容器", 1 * 1024**3))
    monkeypatch.setattr(native, "_free_bytes", lambda p: 50 * 1024**3)
    seen = {}

    def fake_remux(src, dst, **kwargs):
        seen["dst"] = dst
        return native.NativeResult(src, dst, "fixed", detail="ok")

    monkeypatch.setattr(native, "remux_native", fake_remux)
    src = tmp_path / "m.mkv"
    src.write_bytes(b"x")

    class Args:
        paths = [src]
        csv = None
        out = tmp_path / "out"
        suffix = "-dv"
        force = False
        dry_run = False
        limit = 0
        no_rpu_check = True
        reserve = 2.0

    code = native.run_from_args(Args(), fix=True)

    assert code == 0
    assert seen["dst"] == tmp_path / "out" / "m-dv.mp4"


# --------------------------------------------------------------------------- 断点续播


def test_verdict_carries_duration_and_moov_position():
    """判定里要带出片长与 moov 位置——续播就绪度要靠它们。"""
    verdict = native.classify(source(), "dvcC", "dvh1", moov_front=True)
    assert verdict.duration == 30.0
    assert verdict.moov_front is True


def test_moov_at_tail_reason_no_longer_claims_resume_is_impossible():
    """2026-11-29 真机复核：本地文件 moov 在尾也能续播，措辞必须改掉。"""
    verdict = native.classify(source(), "dvcC", "dvh1", moov_front=False)
    joined = " ".join(verdict.reasons)
    assert "moov 排在 mdat 之后" in joined
    assert "网络渐进拉取" in joined
    assert "断点续播不成立" not in joined, "旧结论已被真机实测推翻，不能再这么写"


def _verdict(action=native.ACTION_OK, *, duration=1200.0, moov_front=True, reasons=()):
    return native.NativeVerdict(
        action,
        reasons=tuple(reasons),
        container="mov,mp4,m4a,3gp,3g2,mj2",
        colour="tv/bt2020/smpte2084/bt2020nc",
        dovi="DoviRecord",
        signalling="dvh1+dvcC",
        duration=duration,
        moov_front=moov_front,
    )


def test_resume_check_ready_when_dv_signalling_conforms(monkeypatch):
    monkeypatch.setattr(native, "inspect", lambda p: _verdict())
    check = native.resume_check("/movie/x-dv.mp4")
    assert check.ready is True
    assert check.status == "可续播"
    assert check.duration == 1200.0
    assert check.moov_front is True


def test_resume_check_not_ready_when_dv_signalling_fails(monkeypatch):
    monkeypatch.setattr(native, "inspect", lambda p: _verdict(native.ACTION_FIX, reasons=("RPU 缺失",)))
    check = native.resume_check("/movie/x.mp4")
    assert check.ready is False
    assert check.status == "不可续播"
    assert "RPU 缺失" in check.notes[0]


def test_resume_check_moov_at_tail_stays_ready_but_is_flagged(monkeypatch):
    """本地文件 moov 在尾也能续播（真机实测），所以仍算就绪，但要提示起播/seek。"""
    monkeypatch.setattr(native, "inspect", lambda p: _verdict(moov_front=False))
    check = native.resume_check("/movie/x.mp4")
    assert check.ready is True
    assert any("网络渐进拉取" in note for note in check.notes)


def test_resume_check_probe_error_is_not_ready(monkeypatch):
    monkeypatch.setattr(native, "inspect", lambda p: native.NativeVerdict(native.ACTION_ERROR, ("探测失败：boom",)))
    check = native.resume_check("/movie/x.mp4")
    assert check.ready is False
    assert "探测失败" in check.notes[0]


def test_resume_report_prints_tv_rules_and_exit_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(native, "inspect", lambda p: _verdict())
    src = tmp_path / "x.mp4"
    src.write_bytes(b"x")

    code = native.resume_report([src])

    out = capsys.readouterr().out
    assert code == 0
    assert "可续播" in out
    assert "HOME" in out, "必须把切后台才是触发条件这件事写出来"
    assert "绝对路径" in out
    assert "verify-resume-tv.sh" in out


def test_resume_report_flags_not_ready(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(native, "inspect", lambda p: _verdict(native.ACTION_SKIP, reasons=("不是 DV 片源",)))
    src = tmp_path / "x.mp4"
    src.write_bytes(b"x")

    assert native.resume_report([src]) == 1
    assert "不可续播" in capsys.readouterr().out


# ── 字幕交付形态提示（2026-12-06 真机实测：内嵌 mov_text **可选**，原 MKV 轨数最多）──

def test_no_subtitle_means_no_caveat():
    assert native.classify(source(), "dvcC", "dvh1").sub_note == ""


def test_text_subtitle_caveat_points_at_original_mkv():
    """文本字幕要提示「原 MKV 轨数最多、优先交付原片」，但**不能**因此改判 action。"""
    v = native.classify(_source_with_subs(["subrip"]), "", "")
    assert "可选" in v.sub_note
    assert "优先交付原 MKV" in v.sub_note
    assert v.action in (native.ACTION_FIX, native.ACTION_SKIP), "字幕风险不该改变 action"


def test_image_subtitle_caveat_says_track_dropped():
    v = native.classify(_source_with_subs(["hdmv_pgs_subtitle"]), "", "")
    assert "整条丢掉" in v.sub_note


def test_bilingual_text_subtitles_counted():
    v = native.classify(_source_with_subs(["subrip", "ass"]), "", "")
    assert "2 条文本字幕轨" in v.sub_note


def test_summarize_reports_subtitled_count_and_warns():
    def row(path, action, size, sub_note=""):
        return native.AuditRow(
            path=path, action=action, container="", colour="", dovi="",
            signalling="", reasons="", size=size, sub_note=sub_note,
        )

    rows = [
        row("/m/a.mp4", native.ACTION_FIX, 5_000_000_000, "源有 1 条文本字幕轨：…不选内嵌字幕轨…"),
        row("/m/b.mp4", native.ACTION_FIX, 4_000_000_000),
        row("/m/c.mkv", native.ACTION_SKIP, 1_000_000_000, "源有 1 条图像字幕轨…"),
    ]
    out = native.summarize(rows)
    assert "2 部带字幕" in out
    assert "1 部本会被判 fix" in out, "待修里带字幕的那部必须点名拦住"
    assert "先别就地替换" in out


def test_summarize_silent_when_no_subtitles():
    rows = [native.AuditRow(
        path="/m/a.mp4", action=native.ACTION_FIX, container="", colour="",
        dovi="", signalling="", reasons="", size=1,
    )]
    assert "带字幕" not in native.summarize(rows)


def test_csv_has_sub_note_column():
    assert "sub_note" in native.CSV_FIELDS
    d = native.AuditRow(
        path="/m/a.mp4", action=native.ACTION_FIX, container="", colour="",
        dovi="", signalling="", reasons="", size=1, sub_note="x",
    ).as_dict()
    assert set(d) == set(native.CSV_FIELDS), "CSV 表头与行数据必须一致"
