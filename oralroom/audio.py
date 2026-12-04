"""确定性原声生成与内容身份工具。

所有“原声”都是程序合成的 WAV（PCM 16-bit mono, 8 kHz），
每段有可听辨的不同旋律/音色。身份一律以 WAV 字节的 SHA-256 为准：
段号、时间偏移、字幕文本都不参与身份判定。

另外提供与浏览器端 web/sync-core.js / app.js 相同窗口的声学包络指纹，
用于在无声卡的无头浏览器里证明“实际解码并播放的就是那段原声”。
"""
from __future__ import annotations

import hashlib
import io
import math
import struct
import wave
from typing import Iterable, Sequence

SAMPLE_RATE = 8000
# 声学指纹窗口：40 ms（与前端 OralRoom.fingerprint 保持一致）
FINGERPRINT_WINDOW_MS = 40
FINGERPRINT_LEVELS = 16  # 0..15 量化


def _note_samples(freq_hz: float, seconds: float, timbre: str, sr: int) -> list[float]:
    n = max(1, int(round(seconds * sr)))
    out: list[float] = []
    attack = max(1, int(0.012 * sr))
    release = max(1, int(0.035 * sr))
    for i in range(n):
        t = i / sr
        phase = 2.0 * math.pi * freq_hz * t
        if timbre == "sine":
            v = math.sin(phase)
        elif timbre == "triangle":
            x = (freq_hz * t) % 1.0
            v = 4.0 * abs(x - 0.5) - 1.0
        elif timbre == "square":
            v = 1.0 if math.sin(phase) >= 0.0 else -1.0
        else:
            raise ValueError(f"unknown timbre: {timbre}")
        env = min(1.0, i / attack, (n - 1 - i) / release)
        out.append(v * env * 0.55)
    return out


def synthesize_wav(notes: Sequence[tuple[float, float]], timbre: str = "sine",
                   sr: int = SAMPLE_RATE) -> bytes:
    """按 (频率Hz, 秒) 音符序列合成一段完整 WAV 字节。"""
    samples: list[float] = []
    for freq, seconds in notes:
        samples.extend(_note_samples(freq, seconds, timbre, sr))
    pcm = struct.pack(
        "<%dh" % len(samples),
        *[max(-32768, min(32767, int(round(s * 32767.0)))) for s in samples],
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wav_pcm(wav_bytes: bytes) -> tuple[int, int, bytes]:
    """返回 (声道数, 采样率, 原始 PCM 字节)。"""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return wf.getnchannels(), wf.getframerate(), wf.readframes(wf.getnframes())


def acoustic_levels(wav_bytes: bytes, window_ms: int = FINGERPRINT_WINDOW_MS,
                    levels: int = FINGERPRINT_LEVELS) -> list[int]:
    """把 WAV 按时间窗算 RMS 并量化为 0..levels-1 的包络序列。

    前端用 decodeAudioData 后在同时间窗上计算同一特征；量化容忍
    int16->float32 解码的微小差异。
    """
    channels, sr, pcm = wav_pcm(wav_bytes)
    assert channels == 1, "demo audio must be mono"
    count = len(pcm) // 2
    frames = struct.unpack("<%dh" % count, pcm) if count else ()
    win = max(1, int(round(sr * window_ms / 1000.0)))
    out: list[int] = []
    for start in range(0, count, win):
        chunk = frames[start:start + win]
        if not chunk:
            out.append(0)
            continue
        acc = 0.0
        for s in chunk:
            x = s / 32768.0
            acc += x * x
        rms = math.sqrt(acc / len(chunk))
        out.append(max(0, min(levels - 1, int(round(rms * (levels - 1))))))
    return out


def acoustic_fingerprint(wav_bytes: bytes) -> dict:
    levels = acoustic_levels(wav_bytes)
    blob = ",".join(str(x) for x in levels).encode("ascii")
    return {
        "levels": levels,
        "fp": hashlib.sha256(blob).hexdigest(),
        "durationMs": int(round(len(wav_pcm(wav_bytes)[2]) / 2 / SAMPLE_RATE * 1000)),
        "size": len(wav_bytes),
        "sha256": sha256_hex(wav_bytes),
    }


def levels_similarity(a: Iterable[int], b: Iterable[int]) -> float:
    """两个包络序列的逐窗一致率（长度不同时按较短者比较）。"""
    la, lb = list(a), list(b)
    n = min(len(la), len(lb))
    if n == 0:
        return 0.0
    same = sum(1 for i in range(n) if la[i] == lb[i])
    return same / n


# ---- 本题演示用的五段“原声”（确定性、可听辨） ----
# A：温暖五声音阶上行再回落（v1 第一段；v3 移位保留，字节完全相同）
SOUND_A = synthesize_wav([
    (392.00, 0.22),  # G4
    (440.00, 0.22),  # A4
    (523.25, 0.22),  # C5
    (587.33, 0.30),  # D5
    (523.25, 0.36),  # C5
], timbre="sine")

# B：较低的下行轮廓（v1 第二段；v3 中被同段号同字幕的新录音替换）
SOUND_B = synthesize_wav([
    (293.66, 0.26),  # D4
    (329.63, 0.26),  # E4
    (392.00, 0.26),  # G4
    (329.63, 0.42),  # E4
], timbre="sine")

# C：明亮快速的高音琶音（v2 途中唯一收到；v3 采用，字节相同、位置再变）
SOUND_C = synthesize_wav([
    (1046.50, 0.12),  # C6
    (1318.51, 0.12),  # E6
    (1567.98, 0.12),  # G6
    (1318.51, 0.36),  # E6
], timbre="sine")

# B2：替换 B 的新声音——三角波、低音、完全不同的旋律
# （在 v3 中占据与旧 B 相同的段号 2 和相同字幕文本，专用于证明元数据不是身份）
SOUND_B2 = synthesize_wav([
    (130.81, 0.34),  # C3
    (196.00, 0.30),  # G3
    (220.00, 0.30),  # A3
    (261.63, 0.30),  # C4
], timbre="triangle")

# D/E：v2 中间卷里尚未下载的后续片段（断连发生在 D 的范围请求上）
SOUND_D = synthesize_wav([
    (880.00, 0.15),  # A5
    (1046.50, 0.35),  # C6
], timbre="square")

SOUND_E = synthesize_wav([
    (698.46, 0.20),  # F5
    (880.00, 0.20),  # A5
    (1046.50, 0.20),  # C6
], timbre="sine")

SOUNDS: dict[str, bytes] = {
    "A": SOUND_A,
    "B": SOUND_B,
    "C": SOUND_C,
    "B2": SOUND_B2,
    "D": SOUND_D,
    "E": SOUND_E,
}
