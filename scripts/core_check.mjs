// 纯逻辑回归：直接导入浏览器使用的 web/sync-core.js，
// 验证“按内容哈希规划范围下载”和“停点内容对账”规则。
// 用法：node scripts/core_check.mjs ；失败时退出码非 0。
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import {
  MAX_AUDIO_BYTES_PER_VOLUME,
  planDownloads,
  reconcileBookmarks,
  bookmarkPlaySha,
  acousticLevelsFromFloat,
  formatMs,
} from '../web/sync-core.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
let failures = 0;
function check(name, cond, detail = '') {
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${name}${detail ? ` — ${detail}` : ''}`);
  if (!cond) failures += 1;
}

const hashA = 'a'.repeat(64);
const hashB = 'b'.repeat(64);
const hashC = 'c'.repeat(64);
const hashB2 = 'd'.repeat(64);

const v1 = {
  revision: 'v1', revisionLabel: '第一版',
  segments: [
    { segmentId: 'v1-seg-A', trackNo: 1, title: 'A', text: '字幕A', sha256: hashA, byteStart: 0, byteEnd: 100 },
    { segmentId: 'v1-seg-B', trackNo: 2, title: 'B', text: '字幕B', sha256: hashB, byteStart: 100, byteEnd: 220 },
  ],
};
const v2 = {
  revision: 'v2', revisionLabel: '第二版',
  segments: [
    { segmentId: 'v2-seg-C', trackNo: 1, title: 'C', text: '字幕C', sha256: hashC, byteStart: 0, byteEnd: 80 },
    { segmentId: 'v2-seg-D', trackNo: 2, title: 'D', text: '字幕D', sha256: 'e'.repeat(64), byteStart: 80, byteEnd: 200 },
  ],
};
const v3 = {
  revision: 'v3', revisionLabel: '第三版',
  segments: [
    { segmentId: 'v3-seg-B', trackNo: 2, title: 'B', text: '字幕B', sha256: hashB2, byteStart: 0, byteEnd: 130 },
    { segmentId: 'v3-seg-A', trackNo: 3, title: 'A', text: '字幕A', sha256: hashA, byteStart: 130, byteEnd: 230 },
    { segmentId: 'v3-seg-C', trackNo: 1, title: 'C', text: '字幕C', sha256: hashC, byteStart: 230, byteEnd: 310 },
  ],
};

check('每卷上限常量为 96 KiB', MAX_AUDIO_BYTES_PER_VOLUME === 96 * 1024);

// v1 首次：全部需要下载
const jobsV1 = planDownloads(v1, new Set());
check('v1 空库规划两段下载', jobsV1.length === 2 && jobsV1[0].segmentId === 'v1-seg-A',
  jobsV1.map((j) => j.segmentId).join(','));

// v2 中断后本机有 A/B/C；规划 v3 时只剩 B2
const preV3 = new Set([hashA, hashB, hashC]);
const jobsV3 = planDownloads(v3, preV3);
check('v3 只规划未保存的 B2 区间',
  jobsV3.length === 1 && jobsV3[0].segmentId === 'v3-seg-B'
  && jobsV3[0].byteStart === 0 && jobsV3[0].byteEnd === 130,
  JSON.stringify(jobsV3));

// 即使 A 在 v3 偏移/段号都变了，哈希命中即复用
const bmA = { id: 'bm-A', audioSha256: hashA, positionMs: 420, trackNo: 1, title: 'A', text: '字幕A', match: null };
const bmB = { id: 'bm-B', audioSha256: hashB, positionMs: 310, trackNo: 2, title: 'B', text: '字幕B', match: null };
const reconciled = reconcileBookmarks([bmA, bmB], v3);
const rA = reconciled.find((b) => b.id === 'bm-A');
const rB = reconciled.find((b) => b.id === 'bm-B');
check('A 停点按哈希接续到移位后的 v3-seg-A（段号3）',
  rA.match.status === 'matched' && rA.match.segmentId === 'v3-seg-A'
  && rA.match.trackNo === 3 && rA.match.positionMs === 420,
  JSON.stringify(rA.match));
check('B 停点待确认，且识别出同段号同字幕的替换段',
  rB.match.status === 'needs-confirmation'
  && rB.match.sameTrackSegmentId === 'v3-seg-B'
  && rB.match.replacementSha256 === hashB2,
  JSON.stringify(rB.match));
check('待确认停点默认仍播放原声音哈希', bookmarkPlaySha(rB) === hashB);
rB.confirmation = { status: 'confirmed-new', audioSha256: hashB2 };
check('用户确认后才改用新声音哈希', bookmarkPlaySha(rB) === hashB2);

// 纯函数不应修改入参
check('reconcile 不修改原始停点对象的 match', bmA.match === null && bmB.match === null);

// 指纹特征对同一信号稳定、对包络节奏不同的信号可分
const sr = 8000;
// X：440Hz 按 100ms 交替通断（窗内 RMS 交替为 0 与满幅）
const toneA = new Float32Array(sr * 1);
for (let i = 0; i < toneA.length; i += 1) {
  const gate = Math.floor(i / (sr * 0.1)) % 2 === 0 ? 1 : 0;
  toneA[i] = Math.sin(2 * Math.PI * 440 * (i / sr)) * 0.5 * gate;
}
// Y：连续 130Hz 稳态音（每个 40ms 窗 RMS 都相近）
const toneB = new Float32Array(sr * 1);
for (let i = 0; i < toneB.length; i += 1) toneB[i] = Math.sin(2 * Math.PI * 130 * (i / sr)) * 0.5;
const lvA1 = acousticLevelsFromFloat(toneA, sr);
const lvA2 = acousticLevelsFromFloat(toneA, sr);
const lvB = acousticLevelsFromFloat(toneB, sr);
check('声学包络指纹对相同音频稳定', JSON.stringify(lvA1) === JSON.stringify(lvA2),
  `${lvA1.length} windows`);
check('声学包络指纹区分不同包络节奏', JSON.stringify(lvA1) !== JSON.stringify(lvB),
  `A=${JSON.stringify(lvA1.slice(0, 8))} B=${JSON.stringify(lvB.slice(0, 8))}`);
check('时间格式化', formatMs(420) === '0:00.4' && formatMs(61234) === '1:01.2');

if (failures) {
  console.error(`\ncore_check: ${failures} 项失败`);
  process.exit(1);
}
console.log('\ncore_check: 全部通过');
