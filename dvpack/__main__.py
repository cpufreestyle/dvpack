"""命令行入口：判定 → 打包 → 起服务，三条命令对应链路的三步。

    python -m dvpack check <文件.mkv>          # 只探测，看它能不能进 MVP
    python -m dvpack pack  <文件.mkv> -o _out/demo --seconds 60
    python -m dvpack serve _out/demo           # 打印给 aTV 的 URL
    python -m dvpack prewarm _out/dv_p7_fix    # Jellyfin 片库批量预热
    python -m dvpack flow _out/dv_p7_fix/_jf/<id>   # 服务端 FRC 插帧，追加 100fps 变体
    python -m dvpack flow _out/dv_p7_fix/_jf/<id> --remaster  # 只补 master 的 flow 行
    python -m dvpack audit <片库>              # 电视原生播放器口径：谁要修、谁已合规
    python -m dvpack native <片库> -o _out/native  # 同口径批量出单个 MP4（不切 HLS，原片只读）

`check` 单独留着是因为片库有 63 个 DV 文件，验收矩阵要逐个判定，不该为了看结论就跑一遍 remux。
`audit` / `native` 走的是另一条链路（电视原生播放器直连 SMB 文件），色彩口径与 Apple 的
「留白」相反，必须显式签 limited + BT.2020/PQ，见 `dvpack.native` 模块注释。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .playlist import (
    bandwidth_from_segments,
    playlist_segment_seconds,
    variant_from_source,
    write_master_playlist,
)
from .bmff import hvcC_param_set_types, parse_file
from .probe import UnknownTransfer, mvp_verdict, probe
from .remux import RemuxError, remux, verify
from .flow import FlowError
from .serve import lan_address, serve as serve_files
from . import prewarm
from . import configcmd
from . import subwarm
from . import subs
from .dvmeta import DvMetaError, extract_rpu, inject_rpu_m5, scan_fmp4, reshape_rpu_roundtrip
from . import flow
from . import native


def _check(path: Path) -> int:
    source = probe(path)
    dovi = source.dovi
    verdict = mvp_verdict(source)
    print(f"{path.name}")
    print(f"  DOVI     : {dovi}")
    print(f"  判定     : {'可打包' if verdict.supported else '不可打包'} —— {verdict.reason}")
    for warning in verdict.warnings:
        print(f"  风险     : {warning}")
    if verdict.supported:
        # CODECS 报的是**打包后**的值：单层 P8/P7 会被转签成 P5（Apple §1.9 只认 P5）
        target = dovi.profile5_target
        print(f"  CODECS   : {target.target_apple_codec}")
        if target != dovi:
            print(f"             （源是 {dovi.target_apple_codec}，打包时转签成 P5）")
        try:
            print(f"  VIDEO-RANGE: {source.video.apple_video_range}")
        except UnknownTransfer as exc:
            print(f"  风险     : {exc}")
    return 0 if verdict.supported else 1


def _pack(path: Path, out: Path, seconds: float | None) -> int:
    out.mkdir(parents=True, exist_ok=True)
    source, output = remux(path, out, seconds=seconds)
    target = source.dovi.profile5_target if source.dovi else None
    result = verify(source, output, target=target)
    print(f"打包: {path.name} → {out}")
    print(f"  信令   : {result.signalling}")
    print(f"  源     : {source.dovi}")
    if target is not None and target != source.dovi:
        print(f"  转签   : → {target}（Apple 官方 P5 写法）")
    print(f"  复读   : {result.output_dovi}")
    print(f"  分片   : {len(output.segments)} 段")
    for problem in result.problems:
        print(f"  问题   : {problem}")
    if not result.ok:
        print("自检未通过，不写 master 列表。")
        return 1

    # 打包了前 N 秒就用 N 算带宽，否则用整片时长。低报会让客户端选错码率、起播就卡。
    duration = seconds or source.duration
    variant = variant_from_source(
        source,
        output.playlist.name,
        bandwidth=bandwidth_from_segments(
            output.segments, duration, playlist_segment_seconds(output.playlist)
        ),
        target=target,
    )
    write_master_playlist(out / "master.m3u8", [variant])
    print(f"  列表   : {out / 'master.m3u8'}")
    return 0


def _serve(root: Path, port: int, host: str) -> int:
    httpd = serve_files(root, port, host=host)
    displayed = host if host != "0.0.0.0" else lan_address()
    print(f"根目录 : {Path(root).resolve()}")
    print(f"aTV 填 : http://{displayed}:{port}/master.m3u8")
    print("Ctrl-C 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def _init(path: Path) -> int:
    """dovi_tool info 口径的独立诊断：对已落盘的 HLS/FMP4 pack 照一遍。

    pack 产物是分段的 init.mp4 + video*.m4s，不是单个媒体文件，
    `check` 走不了（那是给原片源用的）。这个子命令复用 bmff/probe 的
    判据：sample entry 必须 dvh1、配置 box 必须规范名 dvcC、init 段 hvcC
    必须自带 VPS/SPS/PPS。适用于 serve 产物与 Apple 官方参考流的对比。
    """
    init = path / "init.mp4" if path.is_dir() else path
    if not init.is_file():
        print(f"失败：找不到 {init}", file=sys.stderr)
        return 2
    report = parse_file(init)
    video = report.video
    print(f"文件    : {init}")
    if video is None:
        print("  结论   : 不通过 —— init 段里没有视频轨")
        return 1
    print(f"  Sample : {video.sample_entry_type}")
    print(f"  DV box : {video.dv_box or '（无）'}（规范名要求 dvcC）")
    present = hvcC_param_set_types(init.read_bytes())
    print(f"  hvcC   : 参数集 {sorted(present)}（要求 VPS/SPS/PPS=32/33/34）")
    try:
        dovi = probe(init).dovi
        print(f"  DOVI   : {dovi}")
    except Exception as e:
        dovi = None
        print(f"  DOVI   : ffprobe 复读失败 —— {e}")
    ok = True
    if not video.declares_dolby_vision:
        print("  问题   : sample entry 不是 dvh1，电视不会走 DV 解码通路")
        ok = False
    if not video.has_dvcC:
        print("  问题   : 缺规范名 dvcC 配置 box（俗名 dvvC ffprobe 读得出，tvOS 只认 dvcC）")
        ok = False
    missing = [nal for nal in (32, 33, 34) if nal not in present]
    if missing:
        print(f"  问题   : init 段 hvcC 缺参数集 {missing}（Apple 要求 VPS/SPS/PPS 随 init 下发）")
        ok = False
    if dovi is None:
        print("  问题   : ffprobe 复读不出 DV record（RPU 位或 profile 读失败）")
        ok = False
    print(f"  结论   : {'通过' if ok else '不通过'}")
    return 0 if ok else 1


def _subs_put(item: str, lang: str, file: Path, *, jf_dir: Path) -> int:
    """subs-put 子命令：把一份字幕放进该片的字幕缓存（_subs/<src指纹>/<lang>.vtt）。

    场景：Jellyfin 源里那条语言是空的（实测某片 en 轨只有 1 条）→ 手工补一份
    英文。dvpack 解析字幕时按语言合并缓存（Jellyfin 缺的那条用缓存补），
    所以放进去就生效；已打过包的片要先 purge 一次让字幕轨重写。
    """
    import json

    from .subsource import subtitle_cache_dir
    from .serve import _src_fingerprint

    if not file.is_file():
        print("失败：找不到字幕文件 %s" % file, file=sys.stderr)
        return 2
    marker = Path(jf_dir) / "_jf" / item / "source.json"
    if not marker.is_file():
        print("失败：找不到 %s（该片还没打过包？先播一次）" % marker, file=sys.stderr)
        return 2
    try:
        src = json.loads(marker.read_text(encoding="utf-8")).get("src", "")
    except Exception:
        src = ""
    if not src:
        print("失败：%s 里没有 src" % marker, file=sys.stderr)
        return 2
    raw = file.read_text(encoding="utf-8", errors="replace")
    if "-->" not in raw:
        print("失败：%s 不像字幕文件（没有 --> 时间轴）" % file, file=sys.stderr)
        return 2
    from . import subs

    body = subs.to_vtt(raw).decode("utf-8", "replace")
    cache = subtitle_cache_dir(jf_dir, _src_fingerprint(src))
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / ("%s.vtt" % lang)
    target.write_text(body, encoding="utf-8")
    print("已写入 %s（%d 字节，%d 条 cue）"
          % (target, len(body.encode("utf-8")), body.count("-->")))
    print("下次播放该片即生效；若打包产物已存在，先清一次："
          " curl http://127.0.0.1:8899/jf/purge?id=%s" % item)
    return 0


def _subcheck(path: Path, *, as_json: bool = False) -> int:
    """subcheck 子命令：体检一个片目录（或批量扫描根）的中英字幕轨对齐。只读。"""
    import json

    dirs: list[Path] = []
    if path.is_file():
        dirs = [path.parent]
    elif (path / "sub_zh.vtt").is_file() or (path / "sub_en.vtt").is_file():
        dirs = [path]
    elif path.is_dir():
        seen: set[Path] = set()
        for vtt in sorted(path.glob("**/sub_*.vtt")):
            if vtt.parent not in seen:
                seen.add(vtt.parent)
                dirs.append(vtt.parent)
    else:
        print(f"失败：{path} 既不是片目录也不是含字幕的根", file=sys.stderr)
        return 2
    if not dirs:
        print("未发现任何 sub_zh.vtt / sub_en.vtt", file=sys.stderr)
        return 1
    reports = [subs.check_subtitle_tracks(d) for d in dirs]
    if as_json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0
    for r in reports:
        zh = "✓" if r["zh_present"] else "✗"
        en = "✓" if r["en_present"] else "✗"
        line = f"{r['dir']}  中文{zh}({r['zh_cues']}) 英文{en}({r['en_cues']})"
        if "median_s" in r:
            line += (f"  中位{r['median_s']:+}s IQR{r['iqr_s']}s"
                     f"  <2s {r['within2_pct']}% >3s {r['over3_pct']}%"
                     f"  挂后{r['lingering_pct']}%")
        line += f"  → {r['verdict']}"
        print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dvpack", description="杜比视界 HLS 打包与投喂")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name, help_text in (
        ("check", "探测并判定"),
        ("pack", "打包成 CMAF/HLS"),
        ("init", "诊断已打包的 init 段（dovi_tool info 口径）"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("path", type=Path)
        if name == "pack":
            sp.add_argument("-o", "--out", type=Path, default=Path("_out/demo"))
            sp.add_argument("--seconds", type=float, default=None, help="只打包前 N 秒，链路验证用")

    sv = sub.add_parser("serve", help="起局域网 HTTP 服务")
    sv.add_argument("root", type=Path, nargs="?", default=Path("_out/demo"))
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="0.0.0.0", help="监听地址；默认全部网卡")

    pw = sub.add_parser("prewarm", help="Jellyfin 片库批量预热：全片包提前打进 serve 缓存")
    prewarm.add_arguments(pw)
    cf = sub.add_parser("config", help="Api-Key 配置：--init 写骨架 / --os-key 落 key / 裸跑展示现状")
    configcmd.add_arguments(cf)
    fl = sub.add_parser("flow", help="服务端 FRC 插帧：给现役 pack 追加 2 倍帧率 DV 变体")
    flow.add_arguments(fl)
    sw = sub.add_parser("subwarm",
                        help="Jellyfin 全库字幕批量预热：中英双语提前抓进 L2 _subs 缓存")
    subwarm.add_arguments(sw)

    sc = sub.add_parser("subcheck", help="逐片体检：中/英字幕轨是否对齐（只读，不动文件）")
    sc.add_argument("path", type=Path,
                    help="片目录（含 sub_zh.vtt/sub_en.vtt），或含多个片目录的根（批量扫描）")
    sc.add_argument("--json", action="store_true", help="输出 JSON（脚本消费用）")

    sp2 = sub.add_parser(
        "subs-put",
        help="把一份字幕（zh/en）放进某片的字幕缓存：源里缺哪语种就补哪语种",
    )
    sp2.add_argument("item", help="片 id（打包目录名，如 _jf/<id>）")
    sp2.add_argument("lang", choices=("zh", "en"), help="语种")
    sp2.add_argument("file", type=Path, help="字幕文件（.srt/.vtt 都行，会归一成 VTT）")
    sp2.add_argument("--jf-dir", type=Path, default=Path("_out/dv_p7_fix"),
                     help="serve 根目录（默认 _out/dv_p7_fix）")

    au = sub.add_parser("audit", help="片库审计：按电视原生播放器口径分类（只读，不动文件）")
    native.add_arguments(au)
    nv = sub.add_parser("native", help="电视原生播放器链路：批量重封装成单个 MP4（原片只读）")
    native.add_arguments(nv)
    rs = sub.add_parser("resume", help="断点续播就绪度判定 + 电视端规则（只读，不动文件）")
    rs.add_argument("paths", type=Path, nargs="+", help="产物文件或目录（目录会递归扫媒体文件）")

    dm = sub.add_parser("dvmeta", help="DV 动态元数据（RPU）诊断与 reshape")
    dm_sub = dm.add_subparsers(dest="dm_cmd", required=True)
    dm_scan = dm_sub.add_parser("scan", help="RPU 存在性普查（纯 Python，不调外部进程）")
    dm_scan.add_argument("path", type=Path, help="fmp4/MP4 文件")
    dm_reshape = dm_sub.add_parser("reshape", help="extract-rpu → inject-m5 → 核对")
    dm_reshape.add_argument("path", type=Path, help="fmp4/MP4 文件")
    dm_reshape.add_argument("-o", "--out", type=Path, default=None, help="输出路径（默认 <stem>.m5<ext>）")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "check":
            return _check(args.path)
        if args.cmd == "pack":
            return _pack(args.path, args.out, args.seconds)
        if args.cmd == "init":
            return _init(args.path)
        if args.cmd == "prewarm":
            return prewarm.run_from_args(args)
        if args.cmd == "config":
            return configcmd.run_from_args(args)
        if args.cmd == "flow":
            return flow.run_from_args(args)
        if args.cmd == "subwarm":
            return subwarm.run_from_args(args)
        if args.cmd == "subs-put":
            return _subs_put(args.item, args.lang, args.file, jf_dir=args.jf_dir)
        if args.cmd == "subcheck":
            return _subcheck(args.path, as_json=args.json)
        if args.cmd == "audit":
            return native.run_from_args(args, fix=False)
        if args.cmd == "native":
            return native.run_from_args(args, fix=True)
        if args.cmd == "resume":
            return native.resume_report(args.paths)
        if args.cmd == "dvmeta":
            if args.dm_cmd == "scan":
                return _dvmeta_scan(args.path)
            if args.dm_cmd == "reshape":
                return _dvmeta_reshape(args.path, args.out)
        return _serve(args.root, args.port, args.host)
    except (RemuxError, FlowError, UnknownTransfer, FileNotFoundError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

def _dvmeta_scan(path: Path) -> int:
    """scan 子命令：用纯 Python 对 fmp4/MP4 做 RPU 存在性普查。"""
    scan = scan_fmp4(path)
    print(f"文件 : {path}")
    print(f"NALU 长度前缀 : {scan.nalu_length_size} 字节")
    print(scan.summary())
    if not scan.rpu_present:
        print("结论 : 无 RPU —— DV 徽标无法点亮，考虑走 dvmeta reshape 路径")
        return 1
    if scan.missing_frames:
        print(f"结论 : RPU 不完整（{len(scan.missing_frames)} 帧缺失），建议走 reshape")
        return 1
    print("结论 : RPU 完整，每帧覆盖")
    return 0


def _dvmeta_reshape(path: Path, out: Path | None) -> int:
    """reshape 子命令：extract-rpu → inject-m5 → 核对。"""
    try:
        m5_path, before, after = reshape_rpu_roundtrip(
            path, keep_intermediates=False
        )
    except DvMetaError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2
    if out and out != m5_path:
        m5_path.rename(out)
        m5_path = out
    print(f"产物   : {m5_path}")
    print(f"注入前 : {before.summary()}")
    print(f"注入后 : {after.summary()}")
    if after.missing_frames:
        print(f"警告：注入后仍有 {len(after.missing_frames)} 帧缺 RPU", file=sys.stderr)
        return 1
    print("结论 : reshape 完成，每帧 RPU 覆盖")
    return 0

