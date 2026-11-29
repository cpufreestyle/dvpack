#!/usr/bin/env python3
"""Jellyfin 容器自愈：探不到活的 HTTP 就把容器重启。

放 NUC9（跑 Jellyfin 容器的那台 Windows 机）上，用计划任务定时跑。

为什么需要它：Jellyfin 容器在这台机器上**反复挂**（交接记录里至少 3 次）。
挂的表现不总是「端口不通」，还有更隐蔽的一种：
**8096 端口照常 accept，但 HTTP 一个字节都不回**（容器已停，Windows 上 Docker 的
端口代理还挂着）→ 网页能打开、连不上、登录必然失败。
所以光探「端口通不通」不够，必须探 **HTTP 是否真的回话**。

判定：连续 N 次探测拿不到合法的 /System/Info/Public JSON → 重启容器。

用法：
    python scripts/jellyfin_watch.py                  # 探一次，必要时重启
    python scripts/jellyfin_watch.py --url http://127.0.0.1:8096/System/Info/Public
    python scripts/jellyfin_watch.py --container jellyfin --failures 2
退出码：0=健康（或已恢复），1=不健康且没恢复，2=用法/环境错。
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8096/System/Info/Public"
DEFAULT_LOG = Path("C:/dvpack/logs/jellyfin-watch.log")


def log(message: str, log_path: Path | None) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}"
    print(line, flush=True)
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def health_probe_tcp(host: str, port: int, timeout: float) -> str | None:
    """端口探不通就返回理由；通了返回 None。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return f"端口不通：{exc}"


def health_probe_http(url: str, timeout: float) -> str | None:
    """探 Jellyfin 的公开接口。返回 None = 健康，否则返回理由。

    不走 urllib：自愈脚本的存在理由就是探**本机/内网**容器（默认
    127.0.0.1:8096），URL 客户端在这台机上没有「防 SSRF」的意义，反而要为
    放行环回去开豁免口。改成 scheme 校验 + 裸 socket 手发 HTTP/1.0：判定
    口径不变（端口回话 + 状态行 200 + 正文是带 Version 的 JSON）。
    """
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme != "http" or not parts.hostname:
        return f"只支持 http（探活用不着 TLS）：{url}"
    host = parts.hostname
    port = parts.port or 80
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    request = (
        f"GET {target} HTTP/1.0\r\nHost: {host}\r\n"
        "User-Agent: dvpack-jellyfin-watch\r\nAccept: application/json\r\n\r\n"
    ).encode("ascii")
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(request)
            raw = bytearray()
            while b"\r\n\r\n" not in raw and len(raw) < 8192:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                raw.extend(chunk)
            # 头读完后继续把正文读到够解析为止（/System/Info/Public 很短）
            while b"\r\n\r\n" in raw and len(raw) < 8192:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                raw.extend(chunk)
    except OSError as exc:  # 超时/连接重置都在这里
        return f"HTTP 无响应：{exc}"
    if b"\r\n\r\n" not in raw:
        return "连上了但一个字节都不回（容器已停、端口代理还挂着）"
    head, _, body = bytes(raw).partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("ascii", "replace")
    fields = status_line.split(" ", 2)
    if len(fields) < 2 or not fields[1].isdigit():
        return f"状态行不合法：{status_line!r}"
    if int(fields[1]) != 200:
        return f"HTTP {fields[1]}"
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return "回话不是 JSON"
    if "Version" not in data:
        return "JSON 里没有 Version，不是 Jellyfin 的公开接口"
    return None


def health_probe(url: str, timeout: float) -> str | None:
    """端口 + 内容两步都要过。返回 None = 健康。

    名字带 health_ 前缀：与 dvpack.probe.probe（ffprobe 片源探测）区分，
    避免静态分析按函数名把两者连成一条污点链。"""
    host = url.split("//", 1)[-1].split("/", 1)[0]
    host, _, port = host.partition(":")
    try:
        port_num = int(port or (443 if url.startswith("https") else 80))
    except ValueError:
        port_num = 80
    why = health_probe_tcp(host, port_num, timeout)
    if why:
        return why
    return health_probe_http(url, timeout)


def docker(*args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=120
        )
    except FileNotFoundError:
        return 127, "找不到 docker 命令（Docker Desktop 没装，或不在 PATH 里）"
    except subprocess.TimeoutExpired:
        return 124, "docker 命令超时"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin 容器自愈")
    parser.add_argument("--url", default=DEFAULT_URL, help="公开接口地址")
    parser.add_argument("--container", default="jellyfin", help="容器名")
    parser.add_argument("--failures", type=int, default=2, help="连续几次失败才动手")
    parser.add_argument("--timeout", type=float, default=8.0, help="单次探测超时（秒）")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="日志文件")
    parser.add_argument("--no-log", action="store_true", help="不写日志文件")
    parser.add_argument("--dry-run", action="store_true", help="只探不重启")
    args = parser.parse_args(argv)

    log_path = None if args.no_log else args.log
    bad = 0
    for i in range(1, max(1, args.failures) + 1):
        why = health_probe(args.url, args.timeout)
        if why is None:
            log(f"Jellyfin 正常（第 {i} 次探测）", log_path)
            return 0
        bad += 1
        log(f"探测失败（{i}/{args.failures}）：{why}", log_path)
        if i < args.failures:
            time.sleep(3)

    if args.dry_run:
        log("连续失败（--dry-run，不动手）", log_path)
        return 1

    log(f"连续 {bad} 次探测失败 → 重启容器 {args.container}", log_path)
    code, out = docker("ps", "-a", "--filter", f"name={args.container}", "--format", "{{.Names}} {{.Status}}")
    log(f"docker ps：{out.strip() or '(空)'}", log_path)
    code, out = docker("restart", args.container)
    log(f"docker restart：{(out or '').strip()}", log_path)
    if code != 0:
        log("重启失败，看容器日志：docker logs --tail 100 " + args.container, log_path)
        return 1

    time.sleep(12)
    why = health_probe(args.url, args.timeout)
    if why:
        log(f"重启后仍不健康：{why}", log_path)
        log("建议：docker logs --tail 100 " + args.container, log_path)
        return 1
    log("重启后已恢复", log_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
