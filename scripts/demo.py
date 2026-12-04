#!/usr/bin/env python3
"""`.pointwise-runtime.json` 登记的 demo 入口（Python 3.11）。

从头演示题面时间线并展示真实证据：
- 启动编目服务（默认 127.0.0.1:8765；端口被占用时自动改用随机端口）；
- Python 参考客户端实跑 v1(A,B 停点) → v2 途中只收 C 断连 →
  v3-only 下先 503 再只补 B2 → A 移位接续、B 停点待确认，
  并打印服务端记录的请求范围；
- 调用真实 Chromium 网页驱动 scripts/browser_check.mjs，
  在浏览器里实际播放、用 IndexedDB 关开复验。
任一业务检查失败则退出码非 0。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from oralroom.catalog import build_world  # noqa: E402
from oralroom.server import create_server  # noqa: E402
from oralroom.engine import run_reference_timeline  # noqa: E402

ART = ROOT / "artifacts"
ART.mkdir(parents=True, exist_ok=True)


def wait_health(url: str, timeout: float = 15.0) -> bool:
    import time
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            with urllib.request.urlopen(url + "/api/health", timeout=2) as r:
                if json.loads(r.read().decode()).get("ok"):
                    return True
        except Exception:
            time.sleep(0.4)
    return False


def start_demo_server():
    world = build_world()
    preferred = int(os.environ.get("ORALROOM_DEMO_PORT", "8765"))
    log_path = ART / "demo-requests.jsonl"
    if log_path.exists():
        log_path.unlink()
    try:
        httpd, scenario = create_server("127.0.0.1", preferred, world=world, log_path=log_path)
        port = preferred
    except OSError:
        httpd, scenario = create_server("127.0.0.1", 0, world=world, log_path=log_path)
        port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    if not wait_health(base):
        raise RuntimeError("demo 服务未能就绪")
    print(f"演示服务：{base}/ （网页可在演示结束后用 `python3 -B -m oralroom serve` 常驻启动）\n",
          flush=True)
    return httpd, scenario, world, base


def main() -> int:
    print("=" * 72)
    print("口述史阅览室 · 真实业务演示（Python 3.11 + 浏览器）")
    print("=" * 72, flush=True)
    httpd, scenario, world, base = start_demo_server()

    # 第一部分：协议级真实时间线（真实 HTTP Range + 真实字节 + 日志断言）
    ref = run_reference_timeline(base, world, narrate=True)
    (ART / "demo-reference-report.json").write_text(
        json.dumps(ref, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    # 第二部分：真实浏览器 UI / 播放 / 持久化
    node = shutil.which("node")
    browser_ok = False
    browser_artifact = ART / "browser-demo.json"
    profile = ART / "browser-profile-demo"
    if not node:
        print("\n[WARN] 未找到 node，跳过真实浏览器阶段（协议级演示仍已完成）。", flush=True)
    else:
        if browser_artifact.exists():
            browser_artifact.unlink()
        cmd = [node, str(ROOT / "scripts" / "browser_check.mjs"),
               "--base-url", base,
               "--artifact", str(browser_artifact),
               "--profile-dir", str(profile),
               "--narrate"]
        try:
            proc = subprocess.run(cmd, cwd=ROOT, timeout=360)
            browser_rc = proc.returncode
        except subprocess.TimeoutExpired:
            browser_rc = 124
            print("[FAIL] 浏览器演示超时", flush=True)
        if browser_artifact.exists():
            brep = json.loads(browser_artifact.read_text(encoding="utf-8"))
            browser_ok = bool(brep.get("ok")) and browser_rc == 0
            print(f"\n浏览器阶段：{sum(1 for c in brep.get('checks', []) if c['ok'])}"
                  f"/{len(brep.get('checks', []))} 项通过", flush=True)
        else:
            browser_ok = False

    # 打印请求范围记录摘要（题面要求“记录请求范围”）
    print("\n" + "-" * 72)
    print("服务端记录的音频范围请求（kind=range）：")
    for e in scenario.records():
        if e.get("kind") != "range":
            continue
        rng = f"{e.get('rangeStart')}-{e.get('rangeEnd')}" if e.get("rangeStart") is not None else "-"
        print(f"  #{e['seq']:>3} {e.get('phase'):<11} {e.get('rev')} {str(e.get('segmentId')):<12} "
              f"Range[{rng}] -> {e.get('status')} sent={e.get('bytesSent')}"
              f"{' ABORTED' if e.get('aborted') else ''}")
    print("-" * 72)

    httpd.shutdown()
    httpd.server_close()

    ok = ref["ok"] and browser_ok
    summary = {
        "ok": ok,
        "referenceChecks": f"{sum(1 for c in ref['checks'] if c['ok'])}/{len(ref['checks'])}",
        "browserArtifact": str(browser_artifact),
        "referenceReport": str(ART / "demo-reference-report.json"),
        "rangeLog": str(ART / "demo-requests.jsonl"),
    }
    (ART / "demo-report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print("\n演示结论：")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if ok:
        print("\n演示成功：v1 的 A/B 已保存；v2 仅 C 到达即断连且本机可播；"
              "v3 只补 B2 缺失字节；移位 A 已实际播放并接续；B 停点待确认；重开浏览器结果保留。")
        return 0
    print("\n演示存在失败项，详见 artifacts/ 下报告。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
