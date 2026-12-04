// 口述史阅览室 · 听读台主控
// 业务规则见 sync-core.js；持久化见 db.js。本文件负责 UI、播放与状态机。

import {
  VOLUME_ID, MAX_AUDIO_BYTES_PER_VOLUME,
  formatBytes, formatMs, shortSha,
  planDownloads, reconcileBookmarks, bookmarkPlaySha,
  acousticLevelsFromFloat, sha256Hex,
} from './sync-core.js';
import * as db from './db.js';

const $ = (sel) => document.querySelector(sel);

const els = {
  claimBtn: $('#claim-btn'),
  syncBtn: $('#sync-btn'),
  banner: $('#sync-banner'),
  versionBadge: $('#version-badge'),
  quotaMeter: $('#quota-meter'),
  segmentSections: $('#segment-sections'),
  player: $('#player'),
  saveBookmarkBtn: $('#save-bookmark-btn'),
  playerNow: $('#player-now'),
  playerTime: $('#player-time'),
  bmList: $('#bm-list'),
  audioLibrary: $('#audio-library'),
};

const REV_LABEL_FALLBACK = { v1: '第一版', v2: '第二版', v3: '第三版' };

// 房间运行态（可序列化部分持久化到 IndexedDB meta）
const room = {
  claimed: false,
  committed: null, // 最近一次完整同步并提交的清单（原承诺版本）
  latest: null,    // 最近一次从编目台取得的清单（目录当前发布/同步目标）
  sync: {
    phase: 'idle', // idle | syncing | partial | failed | quota | committed
    targetRevision: null,
    targetLabel: null,
    received: [],
    reused: [],
    ranges: [],
    error: null,
    updatedAt: null,
  },
  bookmarks: [],
  audio: new Map(), // sha256 -> 音频记录（含 ArrayBuffer bytes）
};

let current = null; // { sha, positionMs, label }
let objectUrl = null;
let audioGraph = null;

const api = {
  ready: false,
  state: () => snapshotState(),
  current: () => (current ? { ...current } : null),
  claim,
  sync,
  playRow,
  playHash,
  seekCurrent,
  saveCurrentBookmark,
  confirmBookmark,
  fingerprint,
  playerEvidence,
  quotaProbe,
  refreshManifest,
};
window.OralRoom = api;

// ---------- 初始化 ----------
async function init() {
  await db.openDB();
  const saved = await db.metaGet('roomState', null);
  if (saved) {
    room.claimed = !!saved.claimed;
    room.committed = saved.committed || null;
    room.latest = saved.latest || null;
    room.sync = { ...room.sync, ...(saved.sync || {}) };
  }
  room.bookmarks = await db.bookmarkAll();
  const records = await db.audioAll();
  for (const rec of records) room.audio.set(rec.sha256, rec);

  bindEvents();
  render();
  // 拉取目录最新清单（失败则继续展示本地已存版本，不影响播放）
  try {
    await refreshManifest();
  } catch (err) {
    room.sync.error = `无法连接编目台读取清单：${err.message}`;
    render();
  } finally {
    api.ready = true;
    render();
  }
}

function bindEvents() {
  els.claimBtn.addEventListener('click', claim);
  els.syncBtn.addEventListener('click', () => { sync().catch((e) => console.error(e)); });
  els.saveBookmarkBtn.addEventListener('click', () => {
    saveCurrentBookmark().catch((e) => { alert(`保存停点失败：${e.message}`); });
  });

  // 事件委托：片段播放 / 停点操作 / 曲库播放
  document.addEventListener('click', (ev) => {
    const playBtn = ev.target.closest('button[data-action="play"]');
    if (playBtn) {
      const row = playBtn.closest('tr[data-row-key]');
      const key = row?.dataset.rowKey || '';
      const [rev, ...rest] = key.split(':');
      const segmentId = rest.join(':');
      playRow(rev, segmentId).catch((e) => alert(`播放失败：${e.message}`));
      return;
    }
    const hashBtn = ev.target.closest('button[data-hash-play]');
    if (hashBtn) {
      playHash(hashBtn.dataset.hashPlay, 0, `本机原声 ${shortSha(hashBtn.dataset.hashPlay)}`)
        .catch((e) => alert(`播放失败：${e.message}`));
      return;
    }
    const bmBtn = ev.target.closest('button[data-bm-action]');
    if (bmBtn) {
      const card = bmBtn.closest('[data-bm-id]');
      const id = card?.dataset.bmId;
      const action = bmBtn.dataset.bmAction;
      if (action === 'confirm') {
        confirmBookmark(id).catch((e) => alert(`确认失败：${e.message}`));
      } else if (action === 'play-original') {
        const bm = room.bookmarks.find((b) => b.id === id);
        if (bm) playHash(bm.audioSha256, bm.positionMs, `原声音 · ${bm.title}`)
          .catch((e) => alert(`播放失败：${e.message}`));
      } else if (action === 'resume') {
        const bm = room.bookmarks.find((b) => b.id === id);
        if (bm) playHash(bookmarkPlaySha(bm), bm.positionMs, `续听 · ${bm.title}`)
          .catch((e) => alert(`播放失败：${e.message}`));
      }
    }
  });

  els.player.addEventListener('timeupdate', () => {
    const a = els.player;
    els.playerTime.textContent = `${formatMs(a.currentTime * 1000)} / ${formatMs((a.duration || 0) * 1000)}`;
    if (current) current.positionMs = Math.round(a.currentTime * 1000);
  });
}

// ---------- 状态持久化 ----------
async function persistRoom() {
  await db.metaSet('roomState', {
    claimed: room.claimed,
    committed: room.committed,
    latest: room.latest,
    sync: room.sync,
    updatedAt: new Date().toISOString(),
  });
}

function snapshotState() {
  const audio = [...room.audio.values()]
    .filter((r) => r.volumeId === VOLUME_ID)
    .map((r) => ({
      sha256: r.sha256, size: r.size || r.bytes?.byteLength || 0,
      volumeId: r.volumeId, mime: r.mime || 'audio/wav', origin: r.origin || null,
    }));
  const used = audio.reduce((s, r) => s + r.size, 0);
  return {
    ready: api.ready,
    claimed: room.claimed,
    committedRevision: room.committed?.revision || null,
    committedLabel: room.committed?.revisionLabel || null,
    latestRevision: room.latest?.revision || null,
    sync: JSON.parse(JSON.stringify(room.sync)),
    bookmarks: JSON.parse(JSON.stringify(room.bookmarks)),
    audio,
    quota: { used, max: MAX_AUDIO_BYTES_PER_VOLUME, remaining: MAX_AUDIO_BYTES_PER_VOLUME - used },
    current: current ? { ...current } : null,
    online: navigator.onLine,
  };
}

// ---------- 业务动作 ----------
async function claim() {
  room.claimed = true;
  await persistRoom();
  render();
}

async function refreshManifest() {
  const resp = await fetch(`/api/volumes/${VOLUME_ID}/manifest`, { cache: 'no-store' });
  if (!resp.ok) throw new Error(`清单 HTTP ${resp.status}`);
  const manifest = await resp.json();
  room.latest = manifest;
  await persistRoom();
  render();
  return manifest;
}

function findManifestByRev(rev) {
  if (room.committed?.revision === rev) return room.committed;
  if (room.latest?.revision === rev) return room.latest;
  return null;
}

function findSegmentAnywhere(sha) {
  for (const m of [room.committed, room.latest]) {
    const seg = (m?.segments || []).find((s) => s.sha256 === sha);
    if (seg) return { rev: m.revision, ...seg };
  }
  for (const rec of room.audio.values()) {
    if (rec.sha256 === sha && rec.origin) {
      return { rev: rec.origin.revision, segmentId: rec.origin.segmentId,
               trackNo: null, title: rec.origin.segmentId, text: '' };
    }
  }
  return null;
}

async function sync() {
  if (room.sync.phase === 'syncing') return { ok: false, busy: true };
  if (!room.claimed) {
    room.claimed = true; // 同步即视为领取（演示流程先点领取，这里兜底）
  }
  let manifest;
  try {
    manifest = await refreshManifest();
  } catch (err) {
    room.sync = { ...room.sync, phase: 'failed', error: `读取清单失败：${err.message}`,
      updatedAt: new Date().toISOString() };
    await persistRoom(); render();
    return { ok: false, error: room.sync.error };
  }

  const prePresent = new Set(
    [...room.audio.values()].filter((r) => r.volumeId === VOLUME_ID).map((r) => r.sha256));
  const jobs = planDownloads(manifest, prePresent);

  room.sync = {
    phase: 'syncing',
    targetRevision: manifest.revision,
    targetLabel: manifest.revisionLabel || REV_LABEL_FALLBACK[manifest.revision] || manifest.revision,
    received: [], reused: [], ranges: [], error: null,
    startedAt: new Date().toISOString(), updatedAt: new Date().toISOString(),
  };
  await persistRoom(); render();

  try {
    for (const job of jobs) {
      const url = manifest.bundle.url;
      const resp = await fetch(url, {
        headers: { Range: `bytes=${job.byteStart}-${job.byteEnd - 1}` },
        cache: 'no-store',
      });
      if (resp.status === 503) {
        const e = new Error('编目台临时不可用（HTTP 503），可稍后重试');
        e.code = 'HTTP_503';
        throw e;
      }
      if (resp.status !== 206 && resp.status !== 200) {
        throw new Error(`范围请求失败 HTTP ${resp.status}（${job.segmentId}）`);
      }
      const buffer = await resp.arrayBuffer();
      if (buffer.byteLength !== job.bytes) {
        throw new Error(`下载不完整：${job.segmentId} 期望 ${job.bytes} 字节，实得 ${buffer.byteLength}`);
      }
      const gotSha = await sha256Hex(buffer);
      if (gotSha !== job.sha256) {
        throw new Error(`音频内容指纹校验失败：${job.segmentId}`);
      }
      await db.putAudioWithQuota({
        volumeId: VOLUME_ID,
        sha256: job.sha256,
        bytes: buffer,
        size: buffer.byteLength,
        mime: 'audio/wav',
        origin: {
          revision: manifest.revision,
          revisionLabel: room.sync.targetLabel,
          segmentId: job.segmentId,
          soundKey: job.soundKey,
          byteStart: job.byteStart,
          byteEnd: job.byteEnd,
          savedAt: new Date().toISOString(),
        },
      });
      room.audio.set(job.sha256, {
        sha256: job.sha256, bytes: buffer, size: buffer.byteLength,
        volumeId: VOLUME_ID, mime: 'audio/wav',
        origin: { revision: manifest.revision, segmentId: job.segmentId },
      });
      room.sync.received.push(job.segmentId);
      room.sync.ranges.push({ segmentId: job.segmentId, start: job.byteStart, end: job.byteEnd });
      room.sync.updatedAt = new Date().toISOString();
      await persistRoom();
      render();
    }

    // 复用发生在本次同步之前已有的哈希
    for (const seg of manifest.segments) {
      if (prePresent.has(seg.sha256)) room.sync.reused.push(seg.segmentId);
    }

    // 全部字节就位后才原子提交新版本，并按内容指纹对账停点
    room.committed = manifest;
    room.latest = manifest;
    room.bookmarks = reconcileBookmarks(room.bookmarks, manifest);
    for (const bm of room.bookmarks) await db.bookmarkPut(bm);
    room.sync.phase = 'committed';
    room.sync.updatedAt = new Date().toISOString();
    await persistRoom();
    render();
    return {
      ok: true, revision: manifest.revision,
      downloaded: room.sync.received, reused: room.sync.reused,
    };
  } catch (err) {
    const networkish = /Failed to fetch|NetworkError|network|断开|截断|不完整|load failed/i.test(err.message || '');
    room.sync.phase = err.code === 'QUOTA_EXCEEDED' ? 'quota'
      : (room.sync.received.length > 0 && networkish ? 'partial' : 'failed');
    room.sync.error = err.message;
    room.sync.updatedAt = new Date().toISOString();
    await persistRoom();
    render();
    return { ok: false, phase: room.sync.phase, error: err.message,
             received: room.sync.received };
  }
}

async function playRow(rev, segmentId) {
  const manifest = findManifestByRev(rev);
  const seg = manifest?.segments?.find((s) => s.segmentId === segmentId);
  if (!seg) throw new Error(`找不到片段 ${rev}/${segmentId}`);
  await playHash(seg.sha256, 0, `${rev.toUpperCase()} 第${seg.trackNo}段 · ${seg.title}`);
}

async function playHash(sha, positionMs = 0, label = '') {
  let rec = room.audio.get(sha);
  if (!rec) rec = await db.audioGet(sha);
  if (!rec) throw new Error('本地音频库中没有该原声字节（可能尚未同步）');
  room.audio.set(sha, rec);
  if (objectUrl) URL.revokeObjectURL(objectUrl);
  const blob = new Blob([rec.bytes], { type: rec.mime || 'audio/wav' });
  objectUrl = URL.createObjectURL(blob);
  const audio = els.player;
  audio.src = objectUrl;
  current = { sha, positionMs: positionMs || 0, label: label || rec.origin?.segmentId || shortSha(sha) };
  els.playerNow.textContent = `正在播放：${current.label}（指纹 ${shortSha(sha)}）`;
  await audio.play();
  if (positionMs > 0) {
    const seek = () => { try { audio.currentTime = positionMs / 1000; } catch { /* ignore */ } };
    if (audio.readyState >= 1) seek();
    else audio.addEventListener('loadedmetadata', seek, { once: true });
  }
  return snapshotState();
}

async function seekCurrent(ms) {
  const audio = els.player;
  audio.currentTime = Math.max(0, ms / 1000);
  if (current) current.positionMs = Math.round(ms);
  await new Promise((r) => setTimeout(r, 80));
  return snapshotState();
}

async function saveCurrentBookmark() {
  if (!current) throw new Error('请先播放一个片段');
  const posMs = Math.round(els.player.currentTime * 1000) || current.positionMs || 0;
  const info = findSegmentAnywhere(current.sha);
  const bm = {
    id: `bm-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
    volumeId: VOLUME_ID,
    audioSha256: current.sha,
    positionMs: posMs,
    createdAt: new Date().toISOString(),
    sourceRevision: info?.rev || room.committed?.revision || 'local',
    sourceSegmentId: info?.segmentId || null,
    trackNo: info?.trackNo ?? null,
    title: info?.title || current.label,
    text: info?.text || '',
    match: null,
  };
  await db.bookmarkPut(bm);
  room.bookmarks.push(bm);
  room.bookmarks = reconcileBookmarks(room.bookmarks, room.committed || room.latest || { segments: [] });
  for (const b of room.bookmarks) await db.bookmarkPut(b);
  await persistRoom();
  render();
  return bm;
}

async function confirmBookmark(id) {
  const bm = room.bookmarks.find((b) => b.id === id);
  if (!bm || !bm.match || bm.match.status !== 'needs-confirmation') return;
  bm.confirmation = {
    status: 'confirmed-new',
    audioSha256: bm.match.replacementSha256,
    segmentId: bm.match.sameTrackSegmentId,
    at: new Date().toISOString(),
  };
  await db.bookmarkPut(bm);
  render();
  return bm;
}

// ---------- 核验用：声学指纹 / 播放证据 / 配额探测 ----------
async function fingerprint(sha) {
  const rec = room.audio.get(sha) || await db.audioGet(sha);
  if (!rec) throw new Error('no audio for ' + sha);
  const Ctx = window.AudioContext || window.webkitAudioContext;
  let ctx;
  try { ctx = new Ctx({ sampleRate: 8000 }); }
  catch { ctx = new Ctx(); }
  const buffer = await ctx.decodeAudioData(rec.bytes.slice(0));
  const samples = buffer.getChannelData(0);
  const levels = acousticLevelsFromFloat(samples, buffer.sampleRate);
  const fp = await sha256Hex(new TextEncoder().encode(levels.join(',')));
  let acc = 0;
  for (let i = 0; i < samples.length; i += 1) acc += samples[i] * samples[i];
  return {
    sha256: sha,
    levels,
    fp,
    sampleRate: buffer.sampleRate,
    durationMs: Math.round(buffer.duration * 1000),
    rms: Math.sqrt(acc / Math.max(1, samples.length)),
  };
}

function ensureAudioGraph() {
  if (audioGraph) return audioGraph;
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const ctx = new Ctx();
  const source = ctx.createMediaElementSource(els.player);
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 1024;
  source.connect(analyser);
  analyser.connect(ctx.destination);
  audioGraph = { ctx, source, analyser, data: new Uint8Array(analyser.fftSize) };
  return audioGraph;
}

async function playerEvidence(sampleMs = 900) {
  const audio = els.player;
  let energyRms = 0;
  try {
    const g = ensureAudioGraph();
    await g.ctx.resume().catch(() => {});
    const start = Date.now();
    let sum = 0;
    let n = 0;
    while (Date.now() - start < sampleMs) {
      g.analyser.getByteTimeDomainData(g.data);
      for (const v of g.data) {
        const x = (v - 128) / 128;
        sum += x * x;
        n += 1;
      }
      await new Promise((r) => setTimeout(r, 60));
    }
    energyRms = Math.sqrt(sum / Math.max(1, n));
  } catch (e) {
    energyRms = -1;
  }
  return {
    paused: audio.paused,
    currentTimeMs: Math.round(audio.currentTime * 1000),
    durationMs: Math.round((audio.duration || 0) * 1000),
    currentSha: current?.sha || null,
    energyRms,
    readyState: audio.readyState,
  };
}

async function quotaProbe() {
  const fakeSize = MAX_AUDIO_BYTES_PER_VOLUME + 1;
  try {
    await db.putAudioWithQuota({
      volumeId: VOLUME_ID,
      sha256: 'probe-oversize-' + Date.now(),
      bytes: new ArrayBuffer(fakeSize),
      size: fakeSize,
      mime: 'audio/wav',
    }, MAX_AUDIO_BYTES_PER_VOLUME);
    return { blocked: false };
  } catch (e) {
    return { blocked: e.code === 'QUOTA_EXCEEDED', code: e.code || null, message: e.message };
  }
}

// ---------- 渲染 ----------
function bannerContent() {
  const s = room.sync;
  const committedLabel = room.committed?.revisionLabel
    || REV_LABEL_FALLBACK[room.committed?.revision] || room.committed?.revision || '—';
  if (s.phase === 'syncing') {
    return {
      cls: 'syncing',
      text: `正在同步：${s.targetLabel}（${s.targetRevision}）……\n`
        + `已收到片段：${s.received.length ? s.received.join('、') : '（等待首个范围响应）'}；`
        + `已复用本机字节：${s.reused.length ? s.reused.join('、') : '暂无'}。`,
    };
  }
  if (s.phase === 'partial') {
    return {
      cls: 'partial',
      text: `同步中断：目标 ${s.targetLabel}（${s.targetRevision}）途中连接断开。\n`
        + `本次已收到：${s.received.join('、') || '无'}；未完成的下载不会提交。\n`
        + `原先承诺可听的 ${committedLabel} 片段仍由本机字节播放，停点保持不变。\n`
        + `错误：${s.error || '网络中断'}`,
    };
  }
  if (s.phase === 'failed') {
    return {
      cls: 'failed',
      text: `同步未完成：${s.targetLabel || room.latest?.revisionLabel || '目录'} 的补取失败（${s.error || '未知错误'}）。\n`
        + `下载未完成，原承诺保持：当前仍可播放 ${committedLabel} 的已存片段，停点不变。可点击“检查并同步”只补缺失字节。`,
    };
  }
  if (s.phase === 'quota') {
    return {
      cls: 'failed',
      text: `本机每卷 96 KiB 音频空间不足，本次保存已拒绝（${s.error}）。\n原承诺的片段与停点保持不变。`,
    };
  }
  if (s.phase === 'committed' && room.committed) {
    const dl = s.received.length ? `新下载 ${s.received.join('、')}` : '无新字节';
    const reuse = s.reused.length ? `复用 ${s.reused.join('、')}` : '';
    return {
      cls: 'committed',
      text: `同步结束：当前可听版本为 ${room.committed.revisionLabel}（${room.committed.revision}）。\n`
        + `${dl}${reuse ? `；${reuse} 按内容指纹复用本机字节` : ''}。`
        + `停点已按原声哈希对账：同一声移位可接续，被换掉的声音需你确认。`,
    };
  }
  if (room.committed) {
    return {
      cls: 'idle',
      text: `已领取本卷；最近完整保存版本：${committedLabel}（${room.committed.revision}）。可随时检查目录更新。`,
    };
  }
  return { cls: 'idle', text: '尚未开始：请先领取本卷，再同步目录。' };
}

function render() {
  // 顶部版本与配额
  const rev = room.committed?.revision || room.latest?.revision;
  const label = room.committed?.revisionLabel || room.latest?.revisionLabel;
  els.versionBadge.textContent = rev
    ? `当前可听：${label || REV_LABEL_FALLBACK[rev] || rev}（${rev}）`
    : '尚未同步任何版本';
  const used = [...room.audio.values()].filter((r) => r.volumeId === VOLUME_ID)
    .reduce((s, r) => s + (r.size || r.bytes?.byteLength || 0), 0);
  els.quotaMeter.textContent = `本机音频 ${formatBytes(used)} / 96 KiB（上限 ${MAX_AUDIO_BYTES_PER_VOLUME} B）`;
  els.claimBtn.textContent = room.claimed ? '✓ 本卷已领取' : '领取本卷';
  els.claimBtn.disabled = false;
  els.syncBtn.disabled = room.sync.phase === 'syncing';
  els.syncBtn.textContent = room.sync.phase === 'syncing' ? '同步中…' : '检查并同步';

  const banner = bannerContent();
  els.banner.className = `sync-banner ${banner.cls}`;
  els.banner.textContent = banner.text;

  renderSegments();
  renderBookmarks();
  renderLibrary();
}

function revTag(manifest, kind) {
  const cls = kind === 'committed' ? 'promise' : kind === 'latest' ? 'current' : 'target';
  const txt = kind === 'committed' ? '已保存承诺版本' : kind === 'latest' ? '编目当前发布' : '同步目标';
  return `<span class="rev-tag ${cls}">${txt}</span>`;
}

function renderSegments() {
  const manifests = [];
  for (const m of [room.committed, room.latest]) {
    if (m && !manifests.some((x) => x.revision === m.revision)) manifests.push(m);
  }
  if (!manifests.length) {
    els.segmentSections.innerHTML = '<p class="empty">目录清单尚未加载。</p>';
    return;
  }
  const blocks = manifests.map((m) => {
    const kind = room.committed?.revision === m.revision ? 'committed'
      : room.latest?.revision === m.revision ? 'latest' : 'target';
    const rows = (m.segments || []).map((seg) => {
      const local = room.audio.has(seg.sha256);
      const rec = room.audio.get(seg.sha256);
      const origin = rec?.origin;
      const badge = local
        ? '<span class="badge playable">● 本机可播</span>'
        : '<span class="badge missing">○ 未保存</span>';
      const originText = local && origin
        ? `<span class="origin">字节来源：${origin.revisionLabel || origin.revision} · ${origin.segmentId}</span>`
        : (room.sync.targetRevision === m.revision && room.sync.phase === 'syncing'
          ? '<span class="badge sync">同步中…</span>' : '');
      return `
        <tr class="seg-row" data-row-key="${m.revision}:${seg.segmentId}" data-playable="${local}">
          <td class="track-cell">第 ${seg.trackNo} 段</td>
          <td>
            <div class="seg-title">${escapeHtml(seg.title)}</div>
            <div class="seg-text">${escapeHtml(seg.text || '')}</div>
            <div class="seg-hash">${shortSha(seg.sha256)} · ${seg.durationMs}ms · ${formatBytes(seg.byteEnd - seg.byteStart)} · [${seg.byteStart},${seg.byteEnd})</div>
          </td>
          <td class="avail-cell">${badge}${originText}</td>
          <td class="play-cell">
            <button class="btn btn-ghost btn-small" type="button" data-action="play"
              ${local ? '' : 'disabled'}>▶ 播放</button>
          </td>
        </tr>`;
    }).join('');
    return `
      <div class="rev-section" data-revision="${m.revision}">
        <div class="rev-head">
          ${escapeHtml(m.revisionLabel || REV_LABEL_FALLBACK[m.revision] || m.revision)}
          <span class="mono">${m.revision}</span>
          ${revTag(m, kind)}
          <span style="font-weight:400;font-size:12px;color:var(--ink-soft)">${escapeHtml(m.publishedAt || '')}</span>
        </div>
        <table class="segments"><tbody>${rows}</tbody></table>
      </div>`;
  });
  els.segmentSections.innerHTML = blocks.join('');
}

function renderBookmarks() {
  if (!room.bookmarks.length) {
    els.bmList.innerHTML = '<p class="empty">还没有停点。播放片段后，在想听的位置点击“保存当前位置停点”。</p>';
    return;
  }
  els.bmList.innerHTML = room.bookmarks.map((bm) => {
    const m = bm.match;
    let statusHtml = '';
    let cardCls = 'matched';
    let actions = '';
    if (bm.confirmation?.status === 'confirmed-new') {
      cardCls = 'confirmed';
      statusHtml = `<div class="bm-status info">你已确认改用新版声音（${escapeHtml(bm.confirmation.segmentId || '')}）。原声音字节仍保留在本机曲库。</div>`;
    } else if (m?.status === 'matched') {
      cardCls = 'matched';
      statusHtml = `<div class="bm-status ok">✓ 已按音频内容指纹接续到 ${escapeHtml(m.revisionLabel || m.revision)} 第 ${m.trackNo} 段（${escapeHtml(m.segmentId)}）；原声移位到新位置，停点 ${formatMs(m.positionMs)} 保留。</div>`;
    } else if (m?.status === 'needs-confirmation') {
      cardCls = 'pending';
      statusHtml = `<div class="bm-status warn">⚠ 停点对应的<b>原声音已被替换</b>：${escapeHtml(m.revisionLabel || m.revision)}`
        + `第 ${m.sameTrackNo ?? '?'} 段（${escapeHtml(m.sameTrackSegmentId || '?')}）与旧停点同段号、同字幕，`
        + `但音频内容指纹不同；段号、时间偏移、字幕都不能证明是同一声。该停点<b>等待你确认</b>，系统不会自动改认。</div>`;
      actions += `<button class="btn btn-ghost btn-small" type="button" data-bm-action="play-original">▶ 播放原声音（本机缓存）</button>`;
      actions += `<button class="btn btn-warm btn-small" type="button" data-bm-action="confirm">确认改用新声音</button>`;
    } else {
      statusHtml = '<div class="bm-status info">停点已保存，等待版本对账。</div>';
    }
    actions += `<button class="btn btn-primary btn-small" type="button" data-bm-action="resume">从停点续听（${formatMs(bm.positionMs)}）</button>`;
    return `
      <div class="bm-card ${cardCls}" data-bm-id="${bm.id}">
        <div class="bm-top">
          <span class="bm-title">📍 ${escapeHtml(bm.title)}
            <span class="bm-src">· 原存于 ${escapeHtml(bm.sourceRevision)} 第 ${bm.trackNo ?? '?'} 段 · 指纹 ${shortSha(bm.audioSha256)}</span>
          </span>
          <span class="bm-pos">${formatMs(bm.positionMs)}</span>
        </div>
        ${statusHtml}
        <div class="bm-actions">${actions}</div>
      </div>`;
  }).join('');
}

function renderLibrary() {
  const records = [...room.audio.values()]
    .filter((r) => r.volumeId === VOLUME_ID)
    .sort((a, b) => String(a.origin?.revision || '').localeCompare(String(b.origin?.revision || ''))
      || String(a.origin?.segmentId || '').localeCompare(String(b.origin?.segmentId || '')));
  if (!records.length) {
    els.audioLibrary.innerHTML = '<p class="empty">本机还没有保存音频字节。</p>';
    return;
  }
  els.audioLibrary.innerHTML = records.map((r) => {
    const o = r.origin || {};
    return `
      <div class="lib-row">
        <span class="lib-hash">${shortSha(r.sha256)}</span>
        <span class="lib-meta">${formatBytes(r.size || r.bytes?.byteLength || 0)} · 来源 ${escapeHtml(o.revisionLabel || o.revision || '?')} / ${escapeHtml(o.segmentId || '?')}${o.soundKey ? ` · 声样 ${escapeHtml(o.soundKey)}` : ''}</span>
        <button class="btn btn-ghost btn-small" type="button" data-hash-play="${r.sha256}">播放</button>
      </div>`;
  }).join('');
}

function escapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

init().catch((err) => {
  console.error('init failed', err);
  els.banner.className = 'sync-banner failed';
  els.banner.textContent = `页面初始化失败：${err.message}`;
  api.ready = true;
});
