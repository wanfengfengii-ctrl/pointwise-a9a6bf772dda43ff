"""编目世界：v1 / v2（中间卷）/ v3（仅存的当前版）。

关键业务事实（与题面演示严格对应）：

- v1 第一版包含 A、B 两段原声，听众已领取并完整保存，留有 A/B 停点；
- v2 第二版的字节束按 [C, D, E] 排列，同步时只完整收到 C，
  在请求 D 的范围时连接被切断（中间卷只留下 C 的字节）；
- 恢复后编目台只提供 v3：字节束按 [B2, A, C] 排列——
  * A 的 WAV 字节与 v1 完全相同，但字节偏移改变、段号从 1 变成 3
    （“原声音移到另一段”）；
  * C 的 WAV 字节与 v2 收到的 C 完全相同，但偏移再次改变（被采用）；
  * B 被 B2 替换：v3 的第 2 段沿用旧 B 的段号与完全相同的字幕，
    但音频 SHA-256 不同——因此旧 B 停点必须等待用户确认。

字节束就是各段自包含 WAV 的顺序拼接；清单用半开区间 [byteStart, byteEnd)
给出每段在字节束中的位置，服务器据此支持 HTTP Range。
"""
from __future__ import annotations

import dataclasses
from typing import Any

from . import VOLUME_ID, MAX_AUDIO_BYTES_PER_VOLUME
from .audio import (
    SOUND_A, SOUND_B, SOUND_B2, SOUND_C, SOUND_D, SOUND_E,
    acoustic_fingerprint, sha256_hex,
)

TITLE = "口述史阅览室 · 沪河记忆（第一卷）"

TEXT_A = "“我小时候，河上的船比现在的汽车还多，天不亮就听见摇橹声。”"
TEXT_B = "“渡口那盏马灯，每晚都要等到最后一条船靠岸，吹灯的人才肯回家。”"
TEXT_C = "“机器搬进船舱那年，我们谁都没说话，只听见铁链碰着船帮响。”"
TEXT_D = "“夜校在仓库二楼，一盏白炽灯底下，三十多个人跟着黑板念名字。”"
TEXT_E = "“后来船都有了马达，可我还是记得橹声，那是河的心跳。”"


@dataclasses.dataclass(frozen=True)
class SegmentSpec:
    segment_id: str
    track_no: int
    title: str
    text: str
    wav: bytes
    sound_key: str  # A/B/C/B2/D/E，供核验对照


@dataclasses.dataclass
class Segment:
    segment_id: str
    track_no: int
    title: str
    text: str
    sound_key: str
    wav: bytes
    sha256: str
    duration_ms: int
    byte_start: int
    byte_end: int

    def to_manifest(self) -> dict[str, Any]:
        return {
            "segmentId": self.segment_id,
            "trackNo": self.track_no,
            "title": self.title,
            "text": self.text,
            "soundKey": self.sound_key,
            "mime": "audio/wav",
            "sha256": self.sha256,
            "durationMs": self.duration_ms,
            "byteStart": self.byte_start,
            "byteEnd": self.byte_end,
        }


@dataclasses.dataclass
class Revision:
    rev: str
    label: str
    published_at: str
    segments: list[Segment]
    bundle: bytes

    def manifest(self, volume_id: str = VOLUME_ID) -> dict[str, Any]:
        return {
            "volumeId": volume_id,
            "title": TITLE,
            "revision": self.rev,
            "revisionLabel": self.label,
            "publishedAt": self.published_at,
            "maxAudioBytesPerVolume": MAX_AUDIO_BYTES_PER_VOLUME,
            "identityRule": "停点身份只认音频字节 SHA-256；段号、时间偏移、字幕相同均不认定为同一声",
            "bundle": {
                "url": f"/catalog/volumes/{volume_id}/revisions/{self.rev}/bundle.bin",
                "size": len(self.bundle),
                "mimeType": "application/octet-stream",
                "encoding": "segment-wav-concat",
            },
            "segments": [s.to_manifest() for s in self.segments],
        }

    def segment_by_id(self, segment_id: str) -> Segment | None:
        for s in self.segments:
            if s.segment_id == segment_id:
                return s
        return None

    def segment_at(self, start: int, end: int) -> Segment | None:
        """找到与请求区间完全一致的段（客户端总是按段区间发 Range）。"""
        for s in self.segments:
            if s.byte_start == start and s.byte_end == end:
                return s
        for s in self.segments:  # 容错：落在某段内
            if s.byte_start <= start and end <= s.byte_end:
                return s
        return None


def _build_revision(rev: str, label: str, published_at: str,
                    specs: list[SegmentSpec]) -> Revision:
    segments: list[Segment] = []
    bundle_parts: list[bytes] = []
    offset = 0
    for spec in specs:
        wav = spec.wav
        start = offset
        end = offset + len(wav)
        fp = acoustic_fingerprint(wav)
        segments.append(Segment(
            segment_id=spec.segment_id,
            track_no=spec.track_no,
            title=spec.title,
            text=spec.text,
            sound_key=spec.sound_key,
            wav=wav,
            sha256=sha256_hex(wav),
            duration_ms=fp["durationMs"],
            byte_start=start,
            byte_end=end,
        ))
        bundle_parts.append(wav)
        offset = end
    return Revision(rev=rev, label=label, published_at=published_at,
                   segments=segments, bundle=b"".join(bundle_parts))


def build_world() -> "World":
    v1 = _build_revision("v1", "第一版", "2026-11-20T09:00:00+08:00", [
        SegmentSpec("v1-seg-A", 1, "第一章 河边的童年", TEXT_A, SOUND_A, "A"),
        SegmentSpec("v1-seg-B", 2, "第二章 渡口的灯光", TEXT_B, SOUND_B, "B"),
    ])
    v2 = _build_revision("v2", "第二版", "2026-11-28T14:30:00+08:00", [
        SegmentSpec("v2-seg-C", 1, "第三章 迁厂那年", TEXT_C, SOUND_C, "C"),
        SegmentSpec("v2-seg-D", 2, "第四章 夜校的灯", TEXT_D, SOUND_D, "D"),
        SegmentSpec("v2-seg-E", 3, "第五章 归航", TEXT_E, SOUND_E, "E"),
    ])
    v3 = _build_revision("v3", "第三版", "2026-12-02T20:10:00+08:00", [
        # 注意顺序：B2 占据束首（与旧 B 同段号 2、同字幕，声音已换）
        SegmentSpec("v3-seg-B", 2, "第二章 渡口的灯光", TEXT_B, SOUND_B2, "B2"),
        # A 移位到束中部、段号 3；字节与 v1 A 完全一致
        SegmentSpec("v3-seg-A", 3, "第一章 河边的童年", TEXT_A, SOUND_A, "A"),
        # C 被采用，移到束尾、段号 1；字节与 v2 C 完全一致
        SegmentSpec("v3-seg-C", 1, "第三章 迁厂那年", TEXT_C, SOUND_C, "C"),
    ])
    return World(volume_id=VOLUME_ID, title=TITLE,
                 revisions={"v1": v1, "v2": v2, "v3": v3},
                 max_audio_bytes=MAX_AUDIO_BYTES_PER_VOLUME)


@dataclasses.dataclass
class World:
    volume_id: str
    title: str
    revisions: dict[str, Revision]
    max_audio_bytes: int

    def manifest(self, rev: str) -> dict[str, Any]:
        return self.revisions[rev].manifest(self.volume_id)

    def acoustic_table(self) -> dict[str, dict[str, Any]]:
        """按声音键给出指纹/哈希，供浏览器核验与 verify 对照。"""
        out: dict[str, dict[str, Any]] = {}
        seen: dict[str, str] = {}
        for rev in self.revisions.values():
            for seg in rev.segments:
                key = seg.sound_key
                fp = acoustic_fingerprint(seg.wav)
                out[key] = {
                    "soundKey": key,
                    "sha256": seg.sha256,
                    "levels": fp["levels"],
                    "fp": fp["fp"],
                    "durationMs": fp["durationMs"],
                    "size": fp["size"],
                    "occurrences": seen.setdefault(key, []),  # type: ignore[arg-type]
                }
                out[key]["occurrences"].append(
                    {"rev": rev.rev, "segmentId": seg.segment_id,
                     "trackNo": seg.track_no, "byteStart": seg.byte_start,
                     "byteEnd": seg.byte_end})
        return out
