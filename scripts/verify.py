#!/usr/bin/env python3
"""`.pointwise-runtime.json` 登记的 verify 入口（Python 3.11）。

实际走完整业务，任何一环失败都以非零退出：
1. 校验运行清单（version=1、kind=web、start/verify/demo 参数数组且入口真实存在）；
2. Node 运行 web/sync-core.js 纯逻辑回归（node 随环境提供）；
3. 按清单登记的 start argv 启动真实服务并探测 / 与 /api/health（若 8765 已有服务则复用）；
4. 在随机端口启动同一服务，Python 参考客户端实跑 v1→v2 中断→v3 恢复时间线，
   并对服务端“请求范围日志”做字节级断言；
5. 重置场景后，用真实 Chromium（Playwright 持久化档案）跑网页全流程，
   含真实播放/声学指纹/IndexedDB 关开浏览器复验；
6. 对浏览器产生的范围日志再做一次“只下载 v3 未保存字节”的断言；
7. 写 artifacts/verify-report.json 并打印总结。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from oralroom.catalog import build_world  # noqa: E402
from oralroom.server import create_server  # noqa: E402
from oralroom.engine import run_reference_timeline, recovery_range_assertions  # noqa: E402

ART = ROOT / "artifacts"
ART.mkdir(parents=True, exist_ok=True)

results: list[dict] = []


def record(group: str, name: str, ok: bool, detail: object = "") -> None:
    results.append({"group": group, "name": name, "ok": bool(ok),
                    "detail": detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)[:2000]})
    print(f"[{'PASS' if ok else 'FAIL'}] ({group}) {name}" + (f" — {detail}" if detail and isinstance(detail, str) else ""),
          flush=True)


def http_get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_health(url: str, timeout: float = 20.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            data = http_get_json(url + "/api/health", timeout=2)
            if data.get("ok"):
                return True
        except Exception:
            time.sleep(0.4)
    return False


def check_runtime_manifest() -> dict | None:
    mf_path = ROOT / ".pointwise-runtime.json"
    try:
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
    except Exception as exc:
        record("manifest", "运行清单可解析", False, repr(exc))
        return None
    ok = mf.get("version") == 1 and mf.get("kind") == "web"
    record("manifest", "version=1 且 kind=web", ok, {"version": mf.get("version"), "kind": mf.get("kind")})
    for key in ("start", "verify", "demo"):
        argv = mf.get(key)
        good = isinstance(argv, list) and len(argv) >= 1 and all(isinstance(x, str) for x in argv)
        record("manifest", f"{key} 为字符串参数数组", good, argv)
        if good:
            exe = shutil.which(argv[0]) or (str(ROOT / argv[0]) if Path(argv[0]).exists() else None)
            record("manifest", f"{key} 可执行文件存在：{argv[0]}", exe is not None)
            # 脚本类参数相对仓库根目录存在
            for arg in argv[1:]:
                if arg.endswith(".py") or arg.endswith(".mjs") or arg.endswith(".js"):
                    exists = (ROOT / arg).exists()
                    record("manifest", f"{key} 入口脚本存在：{arg}", exists)
    return mf if ok else mf


def run_core_check() -> bool:
    node = shutil.which("node")
    if not node:
        record("core-js", "node 可用（运行 sync-core 回归）", False, "PATH 中没有 node")
        return False
    proc = subprocess.run([node, str(ROOT / "scripts" / "core_check.mjs")],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)
    print(proc.stdout, flush=True)
    if proc.stderr.strip():
        print(proc.stderr, file=sys.stderr, flush=True)
    ok = proc.returncode == 0
    record("core-js", "web/sync-core.js 纯逻辑回归全部通过", ok, f"rc={proc.returncode}")
    return ok


def boot_registered_start(mf: dict) -> tuple[str, object | None]:
    """启动清单登记的 start；若 8765 已有服务则复用。返回 (base_url, proc_or_None)。"""
    base = "http://127.0.0.1:8765"
    if wait_health(base, timeout=1.5):
        try:
            html = urllib.request.urlopen(base + "/", timeout=3).read().decode("utf-8", "ignore")
            record("start-entry", "已在运行的登记 start 服务提供网页（复用 8765）",
                   "口述史阅览室" in html)
        except Exception as exc:
            record("start-entry", "已在运行的 start 服务网页可访问", False, repr(exc))
        return base, None
    argv = mf["start"]
    log_fh = (ART / "start-server.log").open("wb")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(argv, cwd=ROOT, stdout=log_fh, stderr=subprocess.STDOUT, env=env)
    try:
        if wait_health(base, timeout=25):
            try:
                html = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8", "ignore")
                ok_html = "口述史阅览室" in html and "app.js" in html
                record("start-entry", "清单 start 命令启动成功且返回听读网页", ok_html,
                       f"pid={proc.pid}")
                health = http_get_json(base + "/api/health")
                record("start-entry", "/api/health 返回 ok 且 Python 3.11",
                       health.get("ok") is True and str(health.get("python", "")).startswith("3.11"),
                       health.get("python"))
            except Exception as exc:
                record("start-entry", "start 服务网页/健康检查", False, repr(exc))
            return base, proc
        record("start-entry", "清单 start 命令在超时内未就绪", False,
               (ART / "start-server.log").read_text(errors="ignore")[-1500:])
        proc.terminate()
        return base, proc
    except Exception:
        proc.terminate()
        raise


def run_browser_check(base: str) -> dict | None:
    node = shutil.which("node")
    if not node:
        record("browser", "node 可用以运行 browser_check", False)
        return None
    artifact = ART / "browser-verify.json"
    profile = ART / "browser-profile-verify"
    if artifact.exists():
        artifact.unlink()
    cmd = [node, str(ROOT / "scripts" / "browser_check.mjs"),
           "--base-url", base,
           "--artifact", str(artifact),
           "--profile-dir", str(profile)]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, timeout=360)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        record("browser", "browser_check 在 360s 内完成", False, "timeout")
        return None
    if not artifact.exists():
        record("browser", "browser_check 产出 artifact", False, f"node rc={rc}")
        return None
    report = json.loads(artifact.read_text(encoding="utf-8"))
    for c in report.get("checks", []):
        record("browser", c["name"], c["ok"], c.get("detail", ""))
    if report.get("fatal"):
        record("browser", "浏览器流程无致命错误", False, report["fatal"][:1500])
    record("browser", "浏览器核验总结果 ok", report.get("ok") is True and rc == 0,
           f"node rc={rc}; {sum(1 for c in report.get('checks', []) if c['ok'])}/{len(report.get('checks', []))}")
    return report


def main() -> int:
    print("=" * 70)
    print("口述史阅览室 · verify：Python 3.11 真实业务核验")
    print("=" * 70)

    mf = check_runtime_manifest()
    core_ok = run_core_check()

    # 登记 start 入口（独立 8765 进程；结束后清理）
    start_proc = None
    try:
        _, start_proc = boot_registered_start(mf or {"start": ["python3", "-B", "-m", "oralroom", "serve"]})
    except Exception as exc:
        record("start-entry", "start 入口启动阶段异常", False, repr(exc))

    # 主核验服务：随机端口，独立请求日志
    world = build_world()
    log_path = ART / "verify-requests.jsonl"
    if log_path.exists():
        log_path.unlink()
    httpd, scenario = create_server("127.0.0.1", 0, world=world, log_path=log_path)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    if not wait_health(base, timeout=10):
        record("reference", "核验专用服务启动", False)
        _write_report(1)
        return 1
    record("server", "核验专用编目服务已启动（随机端口 + Range 日志落盘）", True, base)

    # 4) Python 参考时间线
    ref = run_reference_timeline(base, world, narrate=True)
    for c in ref["checks"]:
        record("reference", c["name"], c["ok"], c.get("detail", ""))

    # 5) 重置后跑真实浏览器全流程
    try:
        req = urllib.request.Request(
            base + "/api/scenario/reset", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except Exception as exc:
        record("browser", "浏览器前场景重置", False, repr(exc))
    browser_report = run_browser_check(base)

    # 6) 浏览器流量的范围日志字节级断言
    pre_v3 = {
        world.revisions["v1"].segment_by_id("v1-seg-A").sha256,
        world.revisions["v1"].segment_by_id("v1-seg-B").sha256,
        world.revisions["v2"].segment_by_id("v2-seg-C").sha256,
    }
    browser_log_checks = recovery_range_assertions(
        scenario.records(), world, pre_v3, require_old_rev_404=False)
    for c in browser_log_checks:
        record("browser-log", c["name"], c["ok"], c.get("detail", ""))
    log_file_ok = log_path.exists() and any(
        json.loads(line).get("kind") == "range" for line in log_path.read_text(
            encoding="utf-8").splitlines() if line.strip())
    record("browser-log", "请求范围已逐行写入 artifacts/verify-requests.jsonl", log_file_ok)

    httpd.shutdown()
    httpd.server_close()
    if start_proc is not None:
        start_proc.terminate()
        try:
            start_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            start_proc.kill()

    return _write_report(0 if all(r["ok"] for r in results) else 1,
                         extra={"referenceOk": ref["ok"],
                                "browserOk": bool(browser_report and browser_report.get("ok"))})


def _write_report(code: int, extra: dict | None = None) -> int:
    failed = [r for r in results if not r["ok"]]
    report = {
        "exitCode": code if failed else 0,
        "total": len(results),
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "failures": failed,
        "results": results,
        **(extra or {}),
    }
    (ART / "verify-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
    print("\n" + "=" * 70)
    print(f"verify 总结：{report['passed']}/{report['total']} 项通过，失败 {report['failed']} 项")
    if failed:
        print("失败项：")
        for r in failed:
            print(f"  - ({r['group']}) {r['name']} :: {r['detail'][:300]}")
    print(f"报告：{ART / 'verify-report.json'}")
    print("=" * 70)
    return report["exitCode"]


if __name__ == "__main__":
    sys.exit(main())
