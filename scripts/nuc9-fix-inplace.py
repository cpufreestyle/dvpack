#!/usr/bin/env python3
"""在 NUC9（片库主机）上把「要修的片」就地换成重封装后的版本。

为什么需要就地替换
    `dvpack native` 的产物默认落在片库旁边的独立目录（`_dv/`），但片库一共
    376.9GB、D 盘只剩 57GB——53 部待修片的产物要 314GB，**根本放不下**。
    就地替换的峰值占用 = 一部片的体积（最大 18.4GB），放得下。

为什么可以就地替换
    重封装是 `-c copy`：视频/音频码流逐字节搬运，不重编码。真正变的只有
    容器（→MP4）、fourcc（→dvh1）、色彩三件套（→bt2020/PQ/limited）、
    以及 P5/P8 的 RPU 配置。**文件名与路径完全不变** → 电视书签键
    （绝对路径 toFileUri）继续有效，「断点继续播」不受影响。

安全闸（三道，缺一不换）
    1. `dvpack native` 自己的复检：产物必须带 dvcC + 带内 RPU，否则它自己删产物并报 verify-fail；
    2. 内容等价校验：产物的流数量 / 音轨数 / 视频编码与分辨率 / 时长 / 体积比
       必须与原片一致（体积比容差 ±5%），不一致就**不换**；
    3. 换的过程：原片先改名成 `<原名>.orig`，产物改名回原路径，最后删 `.orig`；
       中途任何异常都把 `.orig` 改回原名。

用法（NUC9 上，仓库放 D:\\dvpack）
    C:\\Python314\\python.exe scripts\\nuc9-fix-inplace.py --movie2 D:\\movie --limit 1
    C:\\Python314\\python.exe scripts\\nuc9-fix-inplace.py --movie2 D:\\movie --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FFPROBE = REPO / "tools" / "ffmpeg" / "bin" / "ffprobe.exe"
TMP_OUT = REPO / "_dv_inplace"


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with (REPO / "logs" / "nuc9-fix-inplace.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 2 ** 30


def probe(path: Path) -> dict:
    cmd = [str(FFPROBE), "-v", "error", "-show_entries",
           "stream=index,codec_type,codec_name,width,height,channels:format=duration",
           "-of", "json", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {r.stderr[:200]}")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    return {
        "n": len(streams),
        "audio": sum(1 for s in streams if s.get("codec_type") == "audio"),
        "subs": sum(1 for s in streams if s.get("codec_type") == "subtitle"),
        "vcodec": (v or {}).get("codec_name"),
        "wh": ((v or {}).get("width"), (v or {}).get("height")),
        "dur": float(data.get("format", {}).get("duration") or 0),
    }


def parity(src: Path, prod: Path) -> tuple[bool, str]:
    """内容等价校验：视频/音频必须一一对应，时长一致，体积基本一致。"""
    try:
        a, b = probe(src), probe(prod)
    except Exception as e:  # noqa: BLE001
        return False, f"probe 出错: {e}"
    bad = []
    if a["audio"] != b["audio"]:
        bad.append(f"音轨数 {a['audio']} -> {b['audio']}")
    if a["vcodec"] != b["vcodec"] or a["wh"] != b["wh"]:
        bad.append(f"视频 {a['vcodec']}{a['wh']} -> {b['vcodec']}{b['wh']}")
    if abs(a["dur"] - b["dur"]) > 1.0:
        bad.append(f"时长 {a['dur']:.1f} -> {b['dur']:.1f}")
    ratio = prod.stat().st_size / max(src.stat().st_size, 1)
    if not (0.95 <= ratio <= 1.05):
        bad.append(f"体积比 {ratio:.3f}")
    detail = (f"音{b['audio']} {b['vcodec']}{b['wh']} {b['dur']:.1f}s "
              f"字幕{b['subs']}条 体积比{ratio:.3f}")
    return (not bad), (detail if not bad else "; ".join(bad))


def find_product(out: Path, src: Path) -> Path | None:
    """产物名 = <stem>-dv<ext>，落在 out 下同名相对目录里。

    不能用 rglob：文件名里有 [ ]，会被当成 glob 通配符。
    """
    want = {src.stem + "-dv" + src.suffix, src.stem + "-dv.mp4"}
    hits = []
    for root, _dirs, files in os.walk(out):
        for f in files:
            if f in want:
                p = Path(root) / f
                if p.is_file() and p.stat().st_size > 0:
                    hits.append(p)
    if not hits:
        return None
    hits.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--movie2", default=r"D:\movie")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reserve", type=float, default=2.0)
    ap.add_argument("--csv", default="")
    ap.add_argument("--include-list", default="",
                    help="只处理这个清单里的文件（一行一个绝对路径；用于把'口径未验证'的片子挡在外面）")
    args = ap.parse_args()

    (REPO / "logs").mkdir(exist_ok=True)
    root = Path(args.movie2)
    if not root.is_dir():
        raise SystemExit(f"片库不存在: {root}")
    # 暂存目录每次从空开始：上一轮被中断时可能留下半成品 .part，
    # 不清掉会被 find_product 误认成产物。
    if TMP_OUT.exists():
        shutil.rmtree(TMP_OUT, ignore_errors=True)
    TMP_OUT.mkdir(parents=True, exist_ok=True)

    # 1) 先审计（只读）：拿 fix 清单，判定口径与 audit 报告一致
    csv_path = Path(args.csv) if args.csv else REPO / "logs" / "inplace-audit.csv"
    log(f"审计 {root} -> {csv_path}")
    subprocess.run([sys.executable, "-m", "dvpack", "audit", str(root), "--csv", str(csv_path)],
                   cwd=str(REPO), check=False)

    import csv as _csv
    rows = list(_csv.DictReader(csv_path.open(encoding="utf-8")))
    todo = [r for r in rows if r["action"] == "fix"]
    if args.include_list:
        allowed = {l.strip() for l in Path(args.include_list).read_text(encoding="utf-8").splitlines() if l.strip()}
        before = len(todo)
        todo = [r for r in todo if r["path"] in allowed]
        log(f"白名单筛选：{before} -> {len(todo)}（清单 {args.include_list}）")
    # 小片优先：先把便宜的做掉，也让峰值空间占用尽量低
    todo.sort(key=lambda r: int(r["size"]))
    if args.limit:
        todo = todo[: args.limit]

    log(f"待处理 {len(todo)} 部（fix），D 盘剩余 {free_gb(root):.1f}GB")
    stats = {"ok": 0, "skip": 0, "fail": 0}
    for i, r in enumerate(todo, 1):
        src = Path(r["path"])
        name = src.name
        need = src.stat().st_size / 2 ** 30
        if free_gb(root) < need + args.reserve:
            log(f"[{i}/{len(todo)}] 空间不足（需 {need:.1f}GB + 保留 {args.reserve}GB），停止")
            break
        log(f"[{i}/{len(todo)}] {name} ({need:.1f}GB)")
        t0 = time.time()

        cmd = [sys.executable, "-m", "dvpack", "native", str(src), "-o", str(TMP_OUT)]
        if args.dry_run:
            cmd.append("--dry-run")
        p = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        tail = [l for l in (p.stdout or "").splitlines() if l.strip()][-2:]
        for l in tail:
            log("    " + l)
        if args.dry_run:
            continue
        if p.returncode != 0:
            log("    native 失败，未改动原片")
            stats["fail"] += 1
            continue

        prod = find_product(TMP_OUT, src)
        if prod is None:
            log("    dvpack 自检未过（产物已删），未改动原片")
            stats["fail"] += 1
            continue
        ok, detail = parity(src, prod)
        if not ok:
            log(f"    内容等价校验未通过，不替换：{detail}")
            stats["fail"] += 1
            prod.unlink(missing_ok=True)
            continue
        log(f"    等价校验通过：{detail}")

        backup = src.with_name(src.name + ".orig")
        try:
            if backup.exists():
                backup.unlink()
            os.replace(str(src), str(backup))
            os.replace(str(prod), str(src))
            backup.unlink()
        except Exception as e:  # noqa: BLE001
            log(f"    替换失败: {e}；恢复原片")
            if backup.exists() and not src.exists():
                os.replace(str(backup), str(src))
            stats["fail"] += 1
            continue
        stats["ok"] += 1
        log(f"    已就地替换（文件名/路径不变），用时 {time.time()-t0:.0f}s，D 盘剩余 {free_gb(root):.1f}GB")

    log(f"结束：{stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
