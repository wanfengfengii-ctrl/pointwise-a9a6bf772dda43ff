"""编目台 HTTP 服务（仅用 Python 标准库，Python 3.11 可运行）。

路由：
  GET  /                         听读网页 index.html
  GET  /app.js /sync-core.js /db.js /styles.css ...  静态资源
  GET  /api/health               健康检查
  GET  /api/world                三版世界与声学指纹（核验用）
  GET  /api/volumes/<vid>/manifest
                                 按场景阶段返回“编目台当前发布”的清单
  GET  /catalog/volumes/<vid>/revisions/<rev>/bundle.bin
                                 字节束，支持 Range；记录每个请求范围
  GET  /api/scenario/state       场景状态
  GET  /api/scenario/requests     已记录的范围请求
  POST /api/scenario/reset       回到 v1 并清空日志
  POST /api/scenario/phase        切换 v1 / v2-partial / v3
  POST /api/scenario/gate        令下一个 v3 范围请求返回 503（一次性）

场景闸门精确复现题面时间线：
- v2-partial 阶段：v2 的 C 段范围正常返回 206；随后 D 段范围只发一半
  响应体并强制断连（浏览器侧表现为网络中断/截断）；
- v3 阶段：只有 v3 仍可服务，v1/v2 字节束一律 404（编目台停止提供旧卷）；
  一次性 gate 可让首个 v3 范围请求 503，用于验证“下载未完成原承诺保持”。
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
import urllib.parse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .catalog import World, build_world

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
DEFAULT_LOG = ROOT_DIR / "artifacts" / "requests.jsonl"

PHASES = ("v1", "v2-partial", "v3")
# v2 中断时完整放行的段（“只收到 C”）
V2_FULL_SEGMENT = "v2-seg-C"
V2_CUT_SEGMENT = "v2-seg-D"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class Scenario:
    """线程安全的剧本状态 + 请求范围日志（内存列表 + JSONL 落盘）。"""

    def __init__(self, world: World, log_path: Path | str | None = DEFAULT_LOG):
        self.world = world
        self.log_path = Path(log_path) if log_path else None
        # RLock：reset/set_phase 持锁后调用 state() 取快照，需要同线程可重入
        self._lock = threading.RLock()
        self.phase = "v1"
        self.fail_next_v3_range = False
        self.requests: list[dict[str, Any]] = []
        self._seq = 0
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            # 每次服务实例使用独立日志文件时由调用方决定是否清空；
            # 默认 requests.jsonl 追加，reset 会截断。

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self.phase = "v1"
            self.fail_next_v3_range = False
            self.requests.clear()
            self._seq = 0
            if self.log_path:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self.log_path.write_text("", encoding="utf-8")
            return self.state()

    def set_phase(self, phase: str) -> dict[str, Any]:
        if phase not in PHASES:
            raise ValueError(f"unknown phase: {phase}")
        with self._lock:
            self.phase = phase
            return self.state()

    def arm_fail_next_v3(self) -> dict[str, Any]:
        with self._lock:
            self.fail_next_v3_range = True
            return self.state()

    def consume_v3_gate(self) -> bool:
        with self._lock:
            was = self.fail_next_v3_range
            self.fail_next_v3_range = False
            return was

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "phase": self.phase,
                "failNextV3Range": self.fail_next_v3_range,
                "rangeRequestCount": sum(
                    1 for r in self.requests if r.get("kind") == "range"),
                "logPath": str(self.log_path) if self.log_path else None,
            }

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     **entry}
            self.requests.append(entry)
            if self.log_path:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return entry

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.requests)


def _parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """解析单区间 Range，返回半开 [start, end)；不支持的形式返回 None。"""
    if not header:
        return 0, size
    if not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].strip().split(",")[0].strip()
    if "-" not in spec:
        return None
    left, right = spec.split("-", 1)
    if left == "":  # bytes=-suffix
        try:
            suffix = int(right)
        except ValueError:
            return None
        start = max(0, size - suffix)
        return start, size
    try:
        start = int(left)
        end = int(right) + 1 if right else size
    except ValueError:
        return None
    if start < 0 or start >= size or end <= start:
        return None
    return start, min(end, size)


def make_handler(world: World, scenario: Scenario, web_dir: Path = WEB_DIR):
    class OralRoomHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "OralRoom/1.0"

        # 静默默认访问日志，业务日志由我们自己写
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        # ---- 基础响应 ----
        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_bytes(self, data: bytes, status: int = 200,
                        content_type: str = "application/octet-stream",
                        extra_headers: list[tuple[str, str]] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in extra_headers or []:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        # ---- 路由 ----
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            try:
                if path == "/api/health":
                    self._send_json({"ok": True, "service": "oralroom",
                                     "python": sys.version.split()[0],
                                     "phase": scenario.phase})
                    return
                if path == "/api/world":
                    self._send_json({
                        "volumeId": world.volume_id,
                        "title": world.title,
                        "maxAudioBytesPerVolume": world.max_audio_bytes,
                        "phase": scenario.phase,
                        "revisions": [world.manifest(r) for r in ("v1", "v2", "v3")],
                        "acoustic": world.acoustic_table(),
                    })
                    return
                if path == "/api/scenario/state":
                    self._send_json(scenario.state())
                    return
                if path == "/api/scenario/requests":
                    self._send_json({"requests": scenario.records()})
                    return
                if path.startswith("/api/volumes/") and path.endswith("/manifest"):
                    vid = path.split("/")[3]
                    if vid != world.volume_id:
                        self._send_json({"error": "unknown_volume", "volumeId": vid}, 404)
                        return
                    rev = {"v1": "v1", "v2-partial": "v2", "v3": "v3"}[scenario.phase]
                    self._send_json(world.manifest(rev))
                    return
                if path.startswith("/catalog/volumes/") and "/revisions/" in path \
                        and path.endswith("/bundle.bin"):
                    self._serve_bundle(path)
                    return
                self._serve_static(path)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as exc:  # 服务端兜底，核验时能看到 500
                try:
                    scenario.record({"kind": "server-error", "path": path,
                                     "error": repr(exc)})
                    self._send_json({"error": "server_error", "detail": repr(exc)}, 500)
                except Exception:
                    self.close_connection = True

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            body = self._read_json_body()
            try:
                if path == "/api/scenario/reset":
                    self._send_json(scenario.reset())
                elif path == "/api/scenario/phase":
                    try:
                        self._send_json(scenario.set_phase(str(body.get("phase", ""))))
                    except ValueError as exc:
                        self._send_json({"error": "bad_phase", "detail": str(exc)}, 400)
                elif path == "/api/scenario/gate":
                    if body.get("failNextV3Range"):
                        self._send_json(scenario.arm_fail_next_v3())
                    else:
                        self._send_json(scenario.state())
                else:
                    self._send_json({"error": "not_found", "path": path}, 404)
            except Exception as exc:
                self._send_json({"error": "server_error", "detail": repr(exc)}, 500)

        # ---- 静态网页 ----
        def _serve_static(self, path: str) -> None:
            if path == "/" or path == "":
                rel = "index.html"
            else:
                rel = path.lstrip("/")
            # 只允许 web 目录内的真实文件，防穿越
            target = (web_dir / rel).resolve()
            if not str(target).startswith(str(web_dir.resolve())) or not target.is_file():
                self._send_bytes(b"not found", 404, "text/plain; charset=utf-8")
                return
            ctype = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
            data = target.read_bytes()
            self._send_bytes(data, 200, ctype,
                             [("Cache-Control", "no-cache")])

        # ---- 字节束 Range + 场景闸门 + 范围日志 ----
        def _serve_bundle(self, path: str) -> None:
            # /catalog/volumes/<vid>/revisions/<rev>/bundle.bin
            parts = path.split("/")
            # ['', 'catalog', 'volumes', vid, 'revisions', rev, 'bundle.bin']
            if len(parts) != 7 or parts[1] != "catalog" or parts[2] != "volumes" \
                    or parts[4] != "revisions" or parts[6] != "bundle.bin":
                self._send_json({"error": "bad_bundle_path"}, 404)
                return
            vid, rev = parts[3], parts[5]
            if vid != world.volume_id or rev not in world.revisions:
                self._send_json({"error": "unknown_revision", "revision": rev}, 404)
                return

            phase = scenario.phase
            # 恢复后编目台只供 v3：旧卷字节束停止提供
            if phase == "v3" and rev != "v3":
                scenario.record({
                    "kind": "range", "method": "GET", "path": path, "rev": rev,
                    "phase": phase, "rangeHeader": self.headers.get("Range"),
                    "status": 404, "bytesSent": 0, "aborted": False,
                    "note": "catalog_no_longer_serves_old_revision",
                })
                self._send_json({"error": "revision_not_served", "revision": rev,
                                 "current": "v3"}, 404)
                return
            if phase == "v1" and rev != "v1":
                self._send_json({"error": "revision_not_current", "revision": rev}, 404)
                return

            revision = world.revisions[rev]
            size = len(revision.bundle)
            rng = _parse_range(self.headers.get("Range"), size)
            if rng is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                scenario.record({"kind": "range", "method": "GET", "path": path,
                                 "rev": rev, "phase": phase,
                                 "rangeHeader": self.headers.get("Range"),
                                 "status": 416, "bytesSent": 0, "aborted": False})
                return
            start, end_exclusive = rng
            length = end_exclusive - start
            seg = revision.segment_at(start, end_exclusive)
            range_header = self.headers.get("Range")
            t0 = time.monotonic()

            # v3 一次性故障闸门：首个 v3 范围请求 503
            if rev == "v3" and scenario.consume_v3_gate():
                scenario.record({
                    "kind": "range", "method": "GET", "path": path, "rev": rev,
                    "segmentId": seg.segment_id if seg else None, "phase": phase,
                    "rangeHeader": range_header, "rangeStart": start,
                    "rangeEnd": end_exclusive, "status": 503, "bytesSent": 0,
                    "aborted": False, "ms": int((time.monotonic() - t0) * 1000),
                    "note": "armed_gate_503",
                })
                self._send_json({"error": "temporary_unavailable",
                                 "message": "编目台临时不可用（演练闸门）"}, 503)
                return

            # v2 断连闸门：C 完整；D（及其它非 C 区间）只发一半即切断
            cut = (phase == "v2-partial" and rev == "v2"
                   and not (seg is not None and seg.segment_id == V2_FULL_SEGMENT))
            if cut:
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range",
                                 f"bytes {start}-{end_exclusive - 1}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                half = max(1, length // 2)
                try:
                    self.wfile.write(revision.bundle[start:start + half])
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                # 强制关闭连接，模拟“下载到一半断网”
                self.close_connection = True
                try:
                    self.connection.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER,
                        __import__("struct").pack("ii", 1, 0))
                except OSError:
                    pass
                scenario.record({
                    "kind": "range", "method": "GET", "path": path, "rev": rev,
                    "segmentId": seg.segment_id if seg else None, "phase": phase,
                    "rangeHeader": range_header, "rangeStart": start,
                    "rangeEnd": end_exclusive, "status": 206,
                    "bytesSent": half, "requestedBytes": length,
                    "aborted": True,
                    "ms": int((time.monotonic() - t0) * 1000),
                    "note": "connection_cut_mid_range",
                })
                return

            # 正常 206（无 Range 头时整束 200 也支持）
            if self.headers.get("Range"):
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range",
                                 f"bytes {start}-{end_exclusive - 1}/{size}")
                status = 206
            else:
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                status = 200
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(revision.bundle[start:end_exclusive])
                self.wfile.flush()
                bytes_sent = length
                aborted = False
            except (BrokenPipeError, ConnectionResetError):
                bytes_sent = 0
                aborted = True
                self.close_connection = True
            scenario.record({
                "kind": "range", "method": "GET", "path": path, "rev": rev,
                "segmentId": seg.segment_id if seg else None, "phase": phase,
                "rangeHeader": range_header, "rangeStart": start,
                "rangeEnd": end_exclusive, "status": status,
                "bytesSent": bytes_sent, "requestedBytes": length,
                "aborted": aborted,
                "ms": int((time.monotonic() - t0) * 1000),
            })

    return OralRoomHandler


def create_server(host: str = "127.0.0.1", port: int = 8765,
                  world: World | None = None,
                  log_path: Path | str | None = DEFAULT_LOG,
                  web_dir: Path = WEB_DIR) -> tuple[ThreadingHTTPServer, Scenario]:
    world = world or build_world()
    scenario = Scenario(world, log_path)
    handler = make_handler(world, scenario, web_dir)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd, scenario


def main(argv: list[str] | None = None) -> int:
    import argparse
    if argv is None:
        argv = sys.argv[1:]
    # 兼容清单/文档中的 `python -m oralroom serve [options]` 写法
    if argv and argv[0] == "serve":
        argv = argv[1:]
    parser = argparse.ArgumentParser(description="口述史阅览室编目服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--log-file", default=str(DEFAULT_LOG))
    args = parser.parse_args(argv)

    httpd, scenario = create_server(args.host, args.port, log_path=args.log_file)
    actual_port = httpd.server_address[1]
    print(f"口述史阅览室服务已启动: http://{args.host}:{actual_port}/", flush=True)
    print(f"请求范围日志: {scenario.log_path}", flush=True)
    print("按 Ctrl+C 停止。", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务…", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
