"""参考客户端 + 题面时间线的 Python 实跑。

它与 web/app.js 使用同一套业务规则：
- 清单驱动、按段字节区间发 HTTP Range；
- 本地音频库以 WAV 字节 SHA-256 为身份，已有哈希的段直接复用；
- 下载失败/截断/配额不足时不提交新版本，已承诺版本与停点保持；
- 提交后按音频哈希对账停点：同哈希→接续；无同哈希→待用户确认。

verify 用它走一遍真实 HTTP 业务并校验服务端请求范围日志；
demo 用它输出带证据的叙述。浏览器端的同一流程由 scripts/browser_check.mjs
通过真实 Chromium + IndexedDB 再走一遍。
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from . import MAX_AUDIO_BYTES_PER_VOLUME, VOLUME_ID
from .audio import levels_similarity, acoustic_levels, sha256_hex
from .catalog import World, build_world


class RangeFetchError(Exception):
    def __init__(self, message: str, *, truncated: bool = False, partial: bytes = b""):
        super().__init__(message)
        self.truncated = truncated
        self.partial = partial


class SyncInterrupted(Exception):
    def __init__(self, events: list[dict[str, Any]]):
        super().__init__("sync interrupted")
        self.events = events


@dataclass
class ReferenceClient:
    base_url: str
    world: World
    max_audio_bytes: int = MAX_AUDIO_BYTES_PER_VOLUME
    store: dict[str, bytes] = field(default_factory=dict)
    origins: dict[str, dict[str, Any]] = field(default_factory=dict)
    bookmarks: list[dict[str, Any]] = field(default_factory=list)
    committed: dict[str, Any] | None = None
    used_bytes: int = 0

    # ---- HTTP 基础 ----
    def _request(self, method: str, path: str, body: dict | None = None,
                 headers: dict[str, str] | None = None, timeout: float = 15.0):
        url = self.base_url + path
        data = None
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw

    def get_manifest(self) -> dict[str, Any]:
        _, manifest = self._request(
            "GET", f"/api/volumes/{VOLUME_ID}/manifest")
        return manifest

    def control(self, path: str, body: dict | None = None) -> dict[str, Any]:
        _, data = self._request("POST", path, body or {})
        return data

    def get_request_log(self) -> list[dict[str, Any]]:
        _, data = self._request("GET", "/api/scenario/requests")
        return data["requests"]

    def probe_bundle(self, rev: str) -> tuple[int, bytes]:
        """直接探测旧卷字节束是否还被提供（恢复后应为 404）。"""
        path = f"/catalog/volumes/{VOLUME_ID}/revisions/{rev}/bundle.bin"
        try:
            status, raw = self._request("GET", path,
                                        headers={"Range": "bytes=0-3"})
            return status, raw if isinstance(raw, bytes) else b""
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read() or b""

    def range_fetch(self, url_path: str, start: int, end_exclusive: int,
                    ) -> tuple[int, bytes]:
        req = urllib.request.Request(
            self.base_url + url_path,
            headers={"Range": f"bytes={start}-{end_exclusive - 1}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 503:
                raise RangeFetchError("HTTP 503 临时不可用") from exc
            raise RangeFetchError(f"HTTP {exc.code}") from exc
        except http.client.IncompleteRead as exc:
            raise RangeFetchError("响应体截断（连接中断）",
                                  truncated=True, partial=exc.partial or b"") from exc
        except (ConnectionResetError, http.client.RemoteDisconnected,
                urllib.error.URLError, OSError) as exc:
            raise RangeFetchError(f"连接断开：{exc!r}", truncated=True) from exc

    # ---- 业务动作 ----
    def sync(self, manifest: dict[str, Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        present = set(self.store)
        for seg in manifest["segments"]:
            sha = seg["sha256"]
            if sha in present:
                events.append({"type": "reuse", "segmentId": seg["segmentId"],
                               "soundKey": seg.get("soundKey"), "sha256": sha})
                continue
            url = manifest["bundle"]["url"]
            want_len = seg["byteEnd"] - seg["byteStart"]
            try:
                status, data = self.range_fetch(
                    url, seg["byteStart"], seg["byteEnd"])
            except RangeFetchError as exc:
                events.append({"type": "fetch-error", "segmentId": seg["segmentId"],
                               "soundKey": seg.get("soundKey"),
                               "error": str(exc), "truncated": exc.truncated})
                raise SyncInterrupted(events) from exc
            if status not in (206, 200) or len(data) != want_len:
                events.append({"type": "truncated", "segmentId": seg["segmentId"],
                               "status": status, "bytes": len(data),
                               "wanted": want_len})
                raise SyncInterrupted(events)
            if sha256_hex(data) != sha:
                raise SyncInterrupted([{"type": "hash-mismatch",
                                        "segmentId": seg["segmentId"]}])
            if self.used_bytes + len(data) > self.max_audio_bytes:
                raise SyncInterrupted([{"type": "quota-exceeded",
                                        "used": self.used_bytes,
                                        "incoming": len(data)}])
            self.store[sha] = data
            self.used_bytes += len(data)
            self.origins[sha] = {
                "revision": manifest["revision"],
                "segmentId": seg["segmentId"],
                "soundKey": seg.get("soundKey"),
                "byteStart": seg["byteStart"],
                "byteEnd": seg["byteEnd"],
            }
            events.append({"type": "downloaded", "segmentId": seg["segmentId"],
                           "soundKey": seg.get("soundKey"), "bytes": len(data),
                           "range": [seg["byteStart"], seg["byteEnd"]]})
        self.committed = manifest
        self.reconcile(manifest)
        return events

    def add_bookmark(self, sha: str, position_ms: int) -> dict[str, Any]:
        seg_info = self._segment_info_for_sha(sha)
        bm = {
            "id": f"bm-{len(self.bookmarks) + 1:03d}",
            "volumeId": VOLUME_ID,
            "audioSha256": sha,
            "positionMs": position_ms,
            "sourceRevision": seg_info["rev"],
            "sourceSegmentId": seg_info["segmentId"],
            "trackNo": seg_info["trackNo"],
            "title": seg_info["title"],
            "text": seg_info["text"],
            "match": None,
        }
        self.bookmarks.append(bm)
        if self.committed:
            self.reconcile(self.committed)
        return bm

    def _segment_info_for_sha(self, sha: str) -> dict[str, Any]:
        for rev in self.world.revisions.values():
            for seg in rev.segments:
                if seg.sha256 == sha:
                    return {"rev": rev.rev, "segmentId": seg.segment_id,
                            "trackNo": seg.track_no, "title": seg.title,
                            "text": seg.text}
        raise KeyError(sha)

    def reconcile(self, manifest: dict[str, Any]) -> None:
        for bm in self.bookmarks:
            hit = next((s for s in manifest["segments"]
                        if s["sha256"] == bm["audioSha256"]), None)
            if hit is not None:
                bm["match"] = {
                    "status": "matched", "revision": manifest["revision"],
                    "segmentId": hit["segmentId"], "trackNo": hit["trackNo"],
                    "positionMs": bm["positionMs"],
                }
            else:
                same_track = next((s for s in manifest["segments"]
                                   if s["trackNo"] == bm["trackNo"]), None)
                same_text = next((s for s in manifest["segments"]
                                  if s["text"] == bm["text"]), None)
                bm["match"] = {
                    "status": "needs-confirmation",
                    "revision": manifest["revision"],
                    "sameTrackSegmentId": same_track["segmentId"] if same_track else None,
                    "sameTextSegmentId": same_text["segmentId"] if same_text else None,
                    "replacementSha256": same_track["sha256"] if same_track else None,
                }


# ---- 日志断言（浏览器日志与参考客户端日志共用） ----
def recovery_range_assertions(entries: list[dict[str, Any]], world: World,
                              pre_v3_hashes: set[str],
                              require_old_rev_404: bool = True
                              ) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    v3 = [e for e in entries if e.get("kind") == "range" and e.get("rev") == "v3"]
    b2 = world.revisions["v3"].segment_by_id("v3-seg-B")
    a3 = world.revisions["v3"].segment_by_id("v3-seg-A")
    c3 = world.revisions["v3"].segment_by_id("v3-seg-C")

    def add(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("v3 阶段存在范围请求记录", len(v3) > 0, f"{len(v3)} 条")
    bad_targets = [e for e in v3 if (e.get("rangeStart"), e.get("rangeEnd"))
                   != (b2.byte_start, b2.byte_end)]
    add("v3 所有范围请求都只指向未保存的 B2 字节区间", not bad_targets,
        [{"segment": e.get("segmentId"), "range": [e.get("rangeStart"), e.get("rangeEnd")],
          "status": e.get("status")} for e in bad_targets])
    ok206 = [e for e in v3 if e.get("status") == 206 and not e.get("aborted")]
    add("v3 恢复下载成功且恰好覆盖 B2 全部字节",
        len(ok206) >= 1 and all(e.get("bytesSent") == b2.byte_end - b2.byte_start
                                for e in ok206),
        [{"segment": e.get("segmentId"), "bytesSent": e.get("bytesSent"),
          "want": b2.byte_end - b2.byte_start} for e in ok206])
    touched_ac = [e for e in v3 if e.get("segmentId") in ("v3-seg-A", "v3-seg-C")]
    add("v3 未对移位保留的 A、采用的 C 发起任何下载请求（字节复用）",
        not touched_ac, [e.get("segmentId") for e in touched_ac])
    missing = [s for s in world.manifest("v3")["segments"]
               if s["sha256"] not in pre_v3_hashes]
    add("按本地已有哈希计算，v3 唯一缺字节的段是替换段 B2",
        [s["segmentId"] for s in missing] == ["v3-seg-B"],
        [s["segmentId"] for s in missing])
    # 旧卷停供探测（仅当调用方在时间线里主动探测时才有日志）
    if require_old_rev_404:
        old404 = [e for e in entries if e.get("kind") == "range"
                  and e.get("rev") in ("v1", "v2") and e.get("phase") == "v3"
                  and e.get("status") == 404]
        add("恢复阶段编目台对旧卷 v1/v2 的字节束返回 404（可停供旧卷）",
            len({e.get("rev") for e in old404}) == 2,
            sorted({e.get("rev") for e in old404}))
    return checks


def identity_assertions(world: World) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    by_key = world.acoustic_table()
    a_v1 = world.revisions["v1"].segment_by_id("v1-seg-A")
    a_v3 = world.revisions["v3"].segment_by_id("v3-seg-A")
    b_v1 = world.revisions["v1"].segment_by_id("v1-seg-B")
    b_v3 = world.revisions["v3"].segment_by_id("v3-seg-B")
    c_v2 = world.revisions["v2"].segment_by_id("v2-seg-C")
    c_v3 = world.revisions["v3"].segment_by_id("v3-seg-C")

    add("A：v1 与 v3 音频字节哈希相同（移位仍是原声音）",
        a_v1.sha256 == a_v3.sha256 == by_key["A"]["sha256"], a_v1.sha256[:12])
    add("A：v3 中偏移与段号确实改变（不是同一段）",
        (a_v1.byte_start, a_v1.byte_end) != (a_v3.byte_start, a_v3.byte_end)
        and a_v1.track_no != a_v3.track_no,
        {"v1": [a_v1.track_no, a_v1.byte_start, a_v1.byte_end],
         "v3": [a_v3.track_no, a_v3.byte_start, a_v3.byte_end]})
    add("C：v2 中间卷与 v3 采用版字节哈希相同",
        c_v2.sha256 == c_v3.sha256 == by_key["C"]["sha256"], c_v2.sha256[:12])
    add("B：旧 B 与 v3 替换段 B2 哈希不同（声音已换）",
        b_v1.sha256 != b_v3.sha256 and by_key["B"]["sha256"] != by_key["B2"]["sha256"],
        {"oldB": b_v1.sha256[:12], "newB2": b_v3.sha256[:12]})
    add("B 陷阱：v3 替换段沿用相同段号与完全相同字幕（元数据不可作身份）",
        b_v1.track_no == b_v3.track_no == 2 and b_v1.text == b_v3.text)
    fps = {k: by_key[k]["levels"] for k in ("A", "B", "C", "B2")}
    add("四段原声声学指纹两两可区分（实际听感不同）",
        all(levels_similarity(fps[x], fps[y]) < 0.85
            for i, x in enumerate(fps) for y in list(fps)[i + 1:]),
        {f"{x}-{y}": round(levels_similarity(fps[x], fps[y]), 2)
         for i, x in enumerate(fps) for y in list(fps)[i + 1:]})
    return checks


# ---- 完整时间线 ----
def run_reference_timeline(base_url: str, world: World | None = None,
                           narrate: bool = False) -> dict[str, Any]:
    world = world or build_world()
    checks: list[dict[str, Any]] = []
    timeline: dict[str, Any] = {}

    def say(msg: str) -> None:
        if narrate:
            print(msg, flush=True)

    def add(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        say(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    client = ReferenceClient(base_url, world)

    # 0) 复位场景
    client.control("/api/scenario/reset")
    say("① 场景复位：编目台发布第一版 v1（含 A、B）。")

    # 1) 领取并完整保存 v1，保存 A/B 停点
    m1 = client.get_manifest()
    add("当前清单是 v1", m1["revision"] == "v1", m1["revisionLabel"])
    ev1 = client.sync(m1)
    add("v1 两段 A/B 均按范围下载并通过哈希校验",
        {e["segmentId"] for e in ev1 if e["type"] == "downloaded"}
        == {"v1-seg-A", "v1-seg-B"},
        [f"{e['segmentId']}:{e['type']}" for e in ev1])
    hash_a = world.revisions["v1"].segment_by_id("v1-seg-A").sha256
    hash_b = world.revisions["v1"].segment_by_id("v1-seg-B").sha256
    bm_a = client.add_bookmark(hash_a, 420)
    bm_b = client.add_bookmark(hash_b, 310)
    add("已保存 A@420ms、B@310ms 两个停点",
        len(client.bookmarks) == 2 and bm_a["match"]["status"] == "matched")
    add("每卷音频保存量未超过 96 KiB",
        client.used_bytes <= MAX_AUDIO_BYTES_PER_VOLUME,
        f"{client.used_bytes} / {MAX_AUDIO_BYTES_PER_VOLUME}")
    timeline["v1"] = {"downloaded": [e for e in ev1],
                      "usedBytes": client.used_bytes,
                      "bookmarks": client.bookmarks}
    say(f"   本机已存 {client.used_bytes} 字节；停点 A=420ms B=310ms。")

    # 2) 切换 v2-partial：同步途中只收到 C，D 范围被切断
    client.control("/api/scenario/phase", {"phase": "v2-partial"})
    say("② 编目台发布第二版 v2；网页开始更新，顺序为 C→D→E。")
    m2 = client.get_manifest()
    add("中断阶段清单目标是 v2", m2["revision"] == "v2")
    interrupted: SyncInterrupted | None = None
    try:
        client.sync(m2)
        add("v2 同步应当在 D 处中断", False, "未发生中断")
    except SyncInterrupted as exc:
        interrupted = exc
        got = [e["segmentId"] for e in exc.events if e["type"] == "downloaded"]
        errs = [e for e in exc.events if e["type"] in ("fetch-error", "truncated")]
        add("v2 只完整收到 C 即断连", got == ["v2-seg-C"], got)
        add("D 的范围请求表现为截断/连接断开", len(errs) == 1
            and errs[0]["segmentId"] == "v2-seg-D", errs)
    add("中断后已提交版本仍为 v1（原承诺保持）",
        client.committed is not None and client.committed["revision"] == "v1")
    add("中断后本地仍可播放 A、B，且 C 字节也在本机",
        all(h in client.store for h in (hash_a, hash_b,
            world.revisions["v2"].segment_by_id("v2-seg-C").sha256)))
    timeline["v2-partial"] = {"interruptEvents": interrupted.events if interrupted else []}
    say("   C 已落本机；D 请求被切断；A/B 仍由 v1 本地字节支撑播放。")

    # 3) 恢复联网：编目台只供 v3；首个 v3 请求先遇 503
    client.control("/api/scenario/gate", {"failNextV3Range": True})
    client.control("/api/scenario/phase", {"phase": "v3"})
    say("③ 网络恢复；编目台只提供第三版 v3（A 移位、采用 C、换掉 B）。")
    m3 = client.get_manifest()
    add("恢复后清单直接是 v3", m3["revision"] == "v3")
    try:
        client.sync(m3)
        add("v3 首次同步应被一次性 503 闸门挡住", False, "未失败")
    except SyncInterrupted as exc:
        add("v3 首次补取在 B2 范围上收到 503",
            any(e["segmentId"] == "v3-seg-B" and "503" in e.get("error", "")
                for e in exc.events), exc.events)
    add("补取未完成时提交版本仍是 v1、两个停点未被改动",
        client.committed["revision"] == "v1" and len(client.bookmarks) == 2
        and all(b["match"] is None or b["match"]["revision"] == "v1"
                for b in client.bookmarks))
    say("   首次补取遇 503；v1 承诺与停点原样保留。")

    # 4) 重试：只下载 v3 未保存的 B2 字节，然后提交并对账停点
    ev3 = client.sync(m3)
    dl = [e for e in ev3 if e["type"] == "downloaded"]
    reuse = [e for e in ev3 if e["type"] == "reuse"]
    add("v3 重试只下载替换段 B2 一个区间",
        [e["segmentId"] for e in dl] == ["v3-seg-B"],
        [f"{e['segmentId']} {e.get('bytes')}B" for e in dl])
    add("v3 的 A、C 全部命中本地哈希复用（来自原卷 v1 与中间卷 v2）",
        {e["segmentId"] for e in reuse} == {"v3-seg-A", "v3-seg-C"},
        [f"{e['segmentId']}<-{client.origins[e['sha256']]['revision']}" for e in reuse])
    add("v3 提交成功", client.committed["revision"] == "v3")
    bm_a = client.bookmarks[0]
    bm_b = client.bookmarks[1]
    add("A 停点按原声哈希接续到移位后的 v3-seg-A（段号 3，位置保留 420ms）",
        bm_a["match"]["status"] == "matched"
        and bm_a["match"]["segmentId"] == "v3-seg-A"
        and bm_a["match"]["trackNo"] == 3
        and bm_a["match"]["positionMs"] == 420, bm_a["match"])
    add("B 停点因声音被换进入待确认（指向同段号同字幕的 v3-seg-B）",
        bm_b["match"]["status"] == "needs-confirmation"
        and bm_b["match"]["sameTrackSegmentId"] == "v3-seg-B"
        and bm_b["match"]["replacementSha256"]
        == world.revisions["v3"].segment_by_id("v3-seg-B").sha256,
        bm_b["match"])
    add("B 停点没有被自动改认（仍指向旧 B 哈希）",
        bm_b["audioSha256"] == hash_b and "confirmation" not in bm_b)
    timeline["v3"] = {"events": ev3, "bookmarks": client.bookmarks,
                      "usedBytes": client.used_bytes,
                      "origins": client.origins}
    say(f"   仅补取 B2 {dl[0]['bytes'] if dl else '?'} 字节；"
        "A 已接续到第 3 段；B 停点待用户确认。")

    # 5) 旧卷停供探测（会在日志里留下 v1/v2 的 404 范围记录）
    s1, _ = client.probe_bundle("v1")
    s2, _ = client.probe_bundle("v2")
    add("编目台已停止提供旧卷：v1/v2 字节束均 404", s1 == 404 and s2 == 404,
        {"v1": s1, "v2": s2})

    # 6) 身份与范围日志总断言
    checks.extend(identity_assertions(world))
    entries = client.get_request_log()
    pre_v3 = {
        world.revisions["v1"].segment_by_id("v1-seg-A").sha256,
        world.revisions["v1"].segment_by_id("v1-seg-B").sha256,
        world.revisions["v2"].segment_by_id("v2-seg-C").sha256,
    }
    checks.extend(recovery_range_assertions(entries, world, pre_v3))
    timeline["requestEntries"] = entries
    timeline["client"] = {
        "storeHashes": sorted(client.store.keys()),
        "usedBytes": client.used_bytes,
        "bookmarks": client.bookmarks,
    }
    failed = [c for c in checks if not c["ok"]]
    say(f"参考时间线核验完成：{len(checks) - len(failed)}/{len(checks)} 通过。")
    return {"checks": checks, "timeline": timeline, "ok": not failed}
