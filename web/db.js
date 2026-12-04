// IndexedDB 持久层：音频字节（内容寻址）、停点、房间状态。
// 关开浏览器后数据仍在；音频以 Blob 方式本地播放，离线可用。
// 每卷音频总量受 96 KiB 上限保护（putAudioWithQuota）。

import { MAX_AUDIO_BYTES_PER_VOLUME } from './sync-core.js';

const DB_NAME = 'oral-history-reading-room';
const DB_VERSION = 1;

let dbPromise = null;

export function openDB() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains('audio')) {
        const store = db.createObjectStore('audio', { keyPath: 'sha256' });
        store.createIndex('volumeId', 'volumeId', { unique: false });
      }
      if (!db.objectStoreNames.contains('bookmarks')) {
        db.createObjectStore('bookmarks', { keyPath: 'id' });
      }
      if (!db.objectStoreNames.contains('meta')) {
        db.createObjectStore('meta', { keyPath: 'key' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error('IndexedDB open failed'));
  });
  return dbPromise;
}

function asPromise(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error('IndexedDB request failed'));
  });
}

async function store(storeName, mode = 'readonly') {
  const db = await openDB();
  return db.transaction(storeName, mode).objectStore(storeName);
}

// ---- meta（房间状态等小 JSON） ----
export async function metaGet(key, fallback = null) {
  const s = await store('meta');
  const row = await asPromise(s.get(key));
  return row === undefined || row === null ? fallback : row.value;
}

export async function metaSet(key, value) {
  const s = await store('meta', 'readwrite');
  await asPromise(s.put({ key, value }));
}

// ---- audio（内容寻址的原声字节） ----
export async function audioPut(record) {
  const s = await store('audio', 'readwrite');
  await asPromise(s.put(record));
}

export async function audioGet(sha256) {
  const s = await store('audio');
  return asPromise(s.get(sha256));
}

export async function audioAll() {
  const s = await store('audio');
  return asPromise(s.getAll());
}

export async function audioKeys() {
  const all = await audioAll();
  return all.map((r) => r.sha256);
}

export async function volumeAudioBytes(volumeId) {
  const all = await audioAll();
  return all
    .filter((r) => r.volumeId === volumeId)
    .reduce((sum, r) => sum + (r.size || (r.bytes?.byteLength ?? 0)), 0);
}

// 带每卷配额的写入：空间不足时抛 QUOTA_EXCEEDED，且绝不写入半截数据。
export async function putAudioWithQuota(record, maxBytes = MAX_AUDIO_BYTES_PER_VOLUME) {
  const incoming = record.size || record.bytes?.byteLength || 0;
  const used = await volumeAudioBytes(record.volumeId);
  if (used + incoming > maxBytes) {
    const err = new Error(
      `每卷音频上限 ${maxBytes} 字节（96 KiB）：本机已存 ${used}，本次需 ${incoming}，空间不足`);
    err.code = 'QUOTA_EXCEEDED';
    err.used = used;
    err.incoming = incoming;
    err.maxBytes = maxBytes;
    throw err;
  }
  await audioPut(record);
  return { used, total: used + incoming, maxBytes };
}

// ---- bookmarks（停点） ----
export async function bookmarkAll() {
  const s = await store('bookmarks');
  const rows = await asPromise(s.getAll());
  return rows.sort((a, b) => (a.createdAt || '').localeCompare(b.createdAt || ''));
}

export async function bookmarkPut(bm) {
  const s = await store('bookmarks', 'readwrite');
  await asPromise(s.put(bm));
}

export async function bookmarkDelete(id) {
  const s = await store('bookmarks', 'readwrite');
  await asPromise(s.delete(id));
}
