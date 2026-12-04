// 口述史阅览室 · 同步与停点对账纯逻辑（浏览器 app.js 与 Node 核验共用）。
// 身份规则：只认音频字节 SHA-256；段号 / 时间偏移 / 字幕相同都不是同一声。

export const VOLUME_ID = 'oral-history-01';
export const MAX_AUDIO_BYTES_PER_VOLUME = 96 * 1024; // 96 KiB

export function formatBytes(n) {
  if (n === null || n === undefined) return '—';
  if (n < 1024) return `${n} B`;
  const kib = n / 1024;
  if (kib < 1024) return `${kib.toFixed(1)} KiB`;
  return `${(kib / 1024).toFixed(2)} MiB`;
}

export function formatMs(ms) {
  const total = Math.max(0, Math.round(ms || 0));
  const m = Math.floor(total / 60000);
  const s = Math.floor((total % 60000) / 1000);
  const cs = Math.floor((total % 1000) / 100);
  return `${m}:${String(s).padStart(2, '0')}.${cs}`;
}

export function shortSha(sha) {
  return sha ? sha.slice(0, 10) : '—';
}

// 规划本次同步需要下载的段：哈希已在本机音频库中的段直接复用，不发请求。
// 每个作业对应清单中的一个精确字节区间（客户端按段发 Range）。
export function planDownloads(manifest, presentHashes) {
  const present = presentHashes instanceof Set ? presentHashes : new Set(presentHashes || []);
  const jobs = [];
  for (const seg of manifest.segments || []) {
    if (!present.has(seg.sha256)) {
      jobs.push({
        segmentId: seg.segmentId,
        soundKey: seg.soundKey || null,
        sha256: seg.sha256,
        byteStart: seg.byteStart,
        byteEnd: seg.byteEnd,
        bytes: seg.byteEnd - seg.byteStart,
      });
    }
  }
  return jobs;
}

export function findSegmentBySha(manifest, sha) {
  return (manifest?.segments || []).find((s) => s.sha256 === sha) || null;
}

// 版本提交后对全部停点做内容身份对账，返回新数组（不修改入参）。
export function reconcileBookmarks(bookmarks, manifest) {
  return (bookmarks || []).map((bm) => {
    const hit = findSegmentBySha(manifest, bm.audioSha256);
    if (hit) {
      return {
        ...bm,
        match: {
          status: 'matched',
          revision: manifest.revision,
          revisionLabel: manifest.revisionLabel || manifest.revision,
          segmentId: hit.segmentId,
          trackNo: hit.trackNo,
          byteStart: hit.byteStart,
          byteEnd: hit.byteEnd,
          positionMs: bm.positionMs,
        },
      };
    }
    // 元数据“陷阱”诊断：同段号 / 同字幕但声音哈希不同。
    const sameTrack = (manifest.segments || []).find((s) => s.trackNo === bm.trackNo) || null;
    const sameText = (manifest.segments || []).find((s) => s.text === bm.text) || null;
    return {
      ...bm,
      match: {
        status: 'needs-confirmation',
        revision: manifest.revision,
        revisionLabel: manifest.revisionLabel || manifest.revision,
        sameTrackSegmentId: sameTrack ? sameTrack.segmentId : null,
        sameTrackNo: sameTrack ? sameTrack.trackNo : null,
        sameTextSegmentId: sameText ? sameText.segmentId : null,
        replacementSha256: sameTrack ? sameTrack.sha256 : null,
        replacementTitle: sameTrack ? sameTrack.title : null,
      },
    };
  });
}

// 停点实际播放应使用的音频哈希：用户确认换新后用新声音，否则始终是原声音。
export function bookmarkPlaySha(bm) {
  return bm?.confirmation?.audioSha256 || bm.audioSha256;
}

// 声学包络指纹（与 oralroom/audio.py 的 acoustic_levels 同窗口同量化）。
export function acousticLevelsFromFloat(samples, sampleRate, windowMs = 40, levels = 16) {
  const win = Math.max(1, Math.round((sampleRate * windowMs) / 1000));
  const out = [];
  for (let start = 0; start < samples.length; start += win) {
    let acc = 0;
    let n = 0;
    for (let i = start; i < Math.min(start + win, samples.length); i += 1) {
      const v = samples[i];
      acc += v * v;
      n += 1;
    }
    const rms = n > 0 ? Math.sqrt(acc / n) : 0;
    out.push(Math.max(0, Math.min(levels - 1, Math.round(rms * (levels - 1)))));
  }
  return out;
}

export async function sha256Hex(buffer) {
  const digest = await crypto.subtle.digest('SHA-256', buffer);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}
