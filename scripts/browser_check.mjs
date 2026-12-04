// 真实浏览器业务核验：用 Playwright + Chromium（持久化用户目录）在网页里
// 走完整题面时间线：
//   v1 领取/同步 A,B → 保存 A/B 停点 → v2 途中只收 C 断连 → 断网本机播放
//   → 恢复后 v3 首个范围 503（原承诺保持）→ 重试只补 B2 → 提交 v3
//   → 移位 A 实际播放+声学指纹一致；B 停点待确认 → 关闭浏览器 → 重开
//   → IndexedDB 恢复全部结果，离线仍可复读移位 A 与 B 待确认状态。
// 结果写入 --artifact JSON；任一检查失败退出码非 0。
import { createRequire } from 'node:module';
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const scriptPath = fileURLToPath(import.meta.url);
const root = path.resolve(path.dirname(scriptPath), '..');

// 本机免 root 解压的 Chromium 依赖库（若存在则注入动态库搜索路径）
const sysrootLib = path.join(root, '.browsertool', 'sysroot', 'usr', 'lib', 'aarch64-linux-gnu');
const sysrootLib2 = path.join(root, '.browsertool', 'sysroot', 'lib', 'aarch64-linux-gnu');
const ldParts = [sysrootLib, sysrootLib2].filter((p) => fs.existsSync(p));
if (ldParts.length) {
  process.env.LD_LIBRARY_PATH = [...ldParts, process.env.LD_LIBRARY_PATH || ''].filter(Boolean).join(':');
}

const require = createRequire(import.meta.url);
let chromium;
try {
  ({ chromium } = require(path.join(root, '.browsertool', 'node_modules', 'playwright')));
} catch {
  try {
    ({ chromium } = require('playwright'));
  } catch (e) {
    console.error('PLAYWRIGHT_UNAVAILABLE：未找到 playwright 模块。', e.message);
    process.exit(2);
  }
}

function parseArgs(argv) {
  const opts = {};
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i].startsWith('--')) {
      const key = argv[i].slice(2);
      opts[key] = argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[++i] : true;
    }
  }
  return opts;
}

const opts = parseArgs(process.argv.slice(2));
const BASE = opts['base-url'] || 'http://127.0.0.1:8765';
const ARTIFACT = opts.artifact || path.join(root, 'artifacts', 'browser-check.json');
const PROFILE = opts['profile-dir'] || path.join(root, 'artifacts', 'browser-profile');
const NARRATE = !!opts.narrate;

const report = {
  kind: 'browser-check',
  baseUrl: BASE,
  startedAt: new Date().toISOString(),
  checks: [],
  stages: {},
  fingerprints: {},
  consoleErrors: [],
  pageErrors: [],
  fatal: null,
};

function check(name, ok, detail = '') {
  const rec = { name, ok: !!ok, detail: typeof detail === 'string' ? detail.slice(0, 3000) : JSON.stringify(detail).slice(0, 3000) };
  report.checks.push(rec);
  console.log(`${rec.ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ` — ${rec.detail}` : ''}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function say(msg) { console.log(`\n=== ${msg} ===`); if (NARRATE) report.narrative = (report.narrative || '') + msg + '\n'; }

function levelsSimilarity(a, b) {
  const n = Math.min(a.length, b.length);
  if (!n) return 0;
  let same = 0;
  for (let i = 0; i < n; i += 1) if (a[i] === b[i]) same += 1;
  return same / n;
}

async function ctl(p, body) {
  const resp = await fetch(BASE + p, {
    method: body ? 'POST' : 'GET',
    headers: { 'content-type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) throw new Error(`control ${p} -> HTTP ${resp.status}`);
  return resp.json();
}

async function main() {
  fs.mkdirSync(path.dirname(ARTIFACT), { recursive: true });
  fs.rmSync(PROFILE, { recursive: true, force: true }); // 每次从干净浏览器档案开始

  const browserOpts = {
    headless: true,
    viewport: { width: 1366, height: 1000 },
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-dev-shm-usage',
      '--autoplay-policy=no-user-gesture-required',
    ],
    ignoreDefaultArgs: ['--mute-audio'],
  };

  say('启动真实 Chromium（持久化档案）并打开听读网页');
  const ctx = await chromium.launchPersistentContext(PROFILE, browserOpts);
  const page = ctx.pages()[0] || await ctx.newPage();
  page.on('console', (m) => { if (m.type() === 'error') report.consoleErrors.push(m.text().slice(0, 500)); });
  page.on('pageerror', (e) => report.pageErrors.push(String(e).slice(0, 800)));

  const getState = () => page.evaluate(() => window.OralRoom.state());
  async function waitState(pred, label, timeout = 30000) {
    const t0 = Date.now();
    let last = null;
    while (Date.now() - t0 < timeout) {
      last = await getState();
      if (pred(last)) return last;
      await sleep(150);
    }
    throw new Error(`waitState 超时：${label}；最后状态=${JSON.stringify(last?.sync || last).slice(0, 800)}`);
  }
  async function waitPlaying(label, timeout = 12000) {
    await page.waitForFunction(() => {
      const a = document.querySelector('#player');
      return a && !a.paused && a.currentTime > 0.05;
    }, null, { timeout });
    await sleep(250); // 让播放时钟前进
    const ev = await page.evaluate(() => window.OralRoom.playerEvidence(700));
    report.stages[label + '_evidence'] = ev;
    return ev;
  }
  async function fingerprintOf(sha, key) {
    const fp = await page.evaluate((h) => window.OralRoom.fingerprint(h), sha);
    report.fingerprints[key] = fp;
    return fp;
  }

  // 服务端世界（期望声学指纹）
  const world = await ctl('/api/world');
  const exp = world.acoustic;
  const hashA = exp.A.sha256;
  const hashB = exp.B.sha256;
  const hashC = exp.C.sha256;
  const hashB2 = exp.B2.sha256;
  check('世界数据：A/B/C/B2 哈希齐备且 A≠B≠B2',
    hashA && hashB && hashC && hashB2 && hashA !== hashB && hashB !== hashB2 && hashA !== hashB2,
    { A: hashA.slice(0, 10), B: hashB.slice(0, 10), C: hashC.slice(0, 10), B2: hashB2.slice(0, 10) });

  await ctl('/api/scenario/reset', {});
  await page.goto(BASE + '/', { waitUntil: 'domcontentloaded', timeout: 20000 });
  await page.waitForFunction(() => window.OralRoom && window.OralRoom.ready === true, null, { timeout: 20000 });
  check('网页加载且 OralRoom API 就绪', true);
  check('页面标题为口述史听读台', /口述史阅览室/.test(await page.title()));

  // ---------- 阶段一：领取 v1，同步 A/B，保存两个停点 ----------
  say('阶段一：领取第一版，同步保存 A、B，并在 A@420ms / B@310ms 保存停点');
  await page.click('#claim-btn');
  await waitState((s) => s.claimed === true, 'claimed');
  await page.click('#sync-btn');
  const s1 = await waitState((s) => s.committedRevision === 'v1' && s.sync.phase === 'committed', 'v1 committed', 30000);
  check('v1 同步完成并提交（A、B 字节入 IndexedDB）',
    s1.committedRevision === 'v1' && s1.audio.length === 2
    && s1.audio.some((a) => a.sha256 === hashA) && s1.audio.some((a) => a.sha256 === hashB),
    `audio=${s1.audio.length} quota=${JSON.stringify(s1.quota)}`);
  check('每卷音频保存量 ≤ 96 KiB', s1.quota.used <= 96 * 1024, `${s1.quota.used} B`);

  await page.click('tr[data-row-key="v1:v1-seg-A"] button[data-action="play"]');
  const evA1 = await waitPlaying('v1_A_play');
  check('v1 中 A 在浏览器真实播放（播放时钟前进）', evA1.currentTimeMs > 100 && !evA1.paused,
    JSON.stringify({ t: evA1.currentTimeMs, energy: evA1.energyRms }));
  await page.evaluate(() => window.OralRoom.seekCurrent(420));
  await page.waitForFunction(() => { const c = window.OralRoom.current(); return c && Math.abs(c.positionMs - 420) < 150; }, null, { timeout: 6000 });
  await page.click('#save-bookmark-btn');
  await waitState((s) => s.bookmarks.length === 1, 'bookmark A');

  await page.click('tr[data-row-key="v1:v1-seg-B"] button[data-action="play"]');
  const evB1 = await waitPlaying('v1_B_play');
  check('v1 中 B 在浏览器真实播放（播放时钟前进）', evB1.currentTimeMs > 100 && !evB1.paused,
    JSON.stringify({ t: evB1.currentTimeMs, energy: evB1.energyRms }));
  await page.evaluate(() => window.OralRoom.seekCurrent(310));
  await page.waitForFunction(() => { const c = window.OralRoom.current(); return c && Math.abs(c.positionMs - 310) < 150; }, null, { timeout: 6000 });
  await page.click('#save-bookmark-btn');
  const s1b = await waitState((s) => s.bookmarks.length === 2, 'bookmarks A+B');
  const bmA = s1b.bookmarks.find((b) => b.audioSha256 === hashA);
  const bmB = s1b.bookmarks.find((b) => b.audioSha256 === hashB);
  check('两个停点已保存（A≈420ms、B≈310ms）且初始对账为 matched',
    !!bmA && Math.abs(bmA.positionMs - 420) < 200 && bmA.match?.status === 'matched'
    && !!bmB && Math.abs(bmB.positionMs - 310) < 200 && bmB.match?.status === 'matched',
    JSON.stringify({ A: bmA?.positionMs, B: bmB?.positionMs }));
  report.stages.after_v1_bookmarks = s1b;

  // ---------- 阶段二：v2 同步途中只收到 C，断连；离线本机播放 ----------
  say('阶段二：切换第二版，同步途中只收到 C 即断开浏览器到编目台连接');
  await ctl('/api/scenario/phase', { phase: 'v2-partial' });
  await page.click('#sync-btn');
  const s2 = await waitState((s) => s.sync.phase === 'partial' && s.sync.targetRevision === 'v2', 'v2 partial', 25000);
  check('网页状态显示正在同步第二版且以 partial 收场',
    s2.sync.targetRevision === 'v2' && s2.sync.received.includes('v2-seg-C')
    && !s2.sync.received.includes('v2-seg-D'),
    JSON.stringify({ phase: s2.sync.phase, received: s2.sync.received, error: s2.sync.error }));
  const banner2 = await page.textContent('#sync-banner');
  check('界面文案明确显示“第二版/v2”与中断原因', /第二版|v2/.test(banner2) && /断开|中断|失败/.test(banner2),
    banner2.replace(/\n/g, ' | ').slice(0, 300));
  const cRow = await page.$('tr[data-row-key="v2:v2-seg-C"]');
  const dRow = await page.$('tr[data-row-key="v2:v2-seg-D"]');
  check('片段表中 C 标记本机可播、D 未保存',
    (await cRow.getAttribute('data-playable')) === 'true'
    && (await dRow.getAttribute('data-playable')) === 'false');
  const aRowV1 = await page.$('tr[data-row-key="v1:v1-seg-A"]');
  const bRowV1 = await page.$('tr[data-row-key="v1:v1-seg-B"]');
  check('中断期间第一版 A、B 行仍在页面且可播（原承诺可见）',
    (await aRowV1.getAttribute('data-playable')) === 'true'
    && (await bRowV1.getAttribute('data-playable')) === 'true');
  check('中断后提交版本仍是 v1（未提交半成品 v2）', s2.committedRevision === 'v1');

  const reqs2 = (await ctl('/api/scenario/requests')).requests;
  const cLog = reqs2.filter((r) => r.kind === 'range' && r.rev === 'v2' && r.segmentId === 'v2-seg-C');
  const dLog = reqs2.filter((r) => r.kind === 'range' && r.rev === 'v2' && r.segmentId === 'v2-seg-D');
  check('服务端范围日志：C 为完整 206（字节数=区间长度）',
    cLog.length === 1 && cLog[0].status === 206 && !cLog[0].aborted
    && cLog[0].bytesSent === cLog[0].rangeEnd - cLog[0].rangeStart,
    JSON.stringify(cLog[0] && { range: [cLog[0].rangeStart, cLog[0].rangeEnd], bytes: cLog[0].bytesSent }));
  check('服务端范围日志：D 请求 206 后被中途切断（aborted，只发一半）',
    dLog.length === 1 && dLog[0].aborted === true && dLog[0].bytesSent < dLog[0].requestedBytes,
    JSON.stringify(dLog[0] && { sent: dLog[0].bytesSent, want: dLog[0].requestedBytes }));

  say('阶段二·离线：关闭浏览器网络，A 仍从 IndexedDB 本地字节播放并做声学指纹比对');
  await ctx.setOffline(true);
  await sleep(400);
  check('navigator.onLine 已变为 false', (await getState()).online === false);
  await page.click('tr[data-row-key="v1:v1-seg-A"] button[data-action="play"]');
  const evAOff = await waitPlaying('offline_A_play');
  const fpAoff = await fingerprintOf(hashA, 'A_offline');
  const simAoff = levelsSimilarity(fpAoff.levels, exp.A.levels);
  check('断网时移位前的 A 仍实际播放（本地 Blob）', evAOff.currentTimeMs > 100 && !evAOff.paused,
    JSON.stringify({ t: evAOff.currentTimeMs, sha: evAOff.currentSha?.slice(0, 10) }));
  check('断网播放的 A 解码声学指纹与编目原声 A 一致', simAoff >= 0.9,
    `similarity=${simAoff.toFixed(3)} browser=${JSON.stringify(fpAoff.levels.slice(0, 12))} python=${JSON.stringify(exp.A.levels.slice(0, 12))} rate=${fpAoff.sampleRate}`);
  await ctx.setOffline(false);
  await sleep(300);

  // ---------- 阶段三：恢复，v3-only，首次 503，重试只补 B2 ----------
  say('阶段三：恢复联网，编目台只供第三版；首次补取遇 503，原承诺保持；重试只下载 B2');
  await ctl('/api/scenario/gate', { failNextV3Range: true });
  await ctl('/api/scenario/phase', { phase: 'v3' });
  await page.click('#sync-btn');
  const s3 = await waitState((s) => s.sync.phase === 'failed' && s.sync.targetRevision === 'v3', 'v3 first failed', 25000);
  check('v3 首次同步在 B2 范围上收到 503 并进入 failed',
    /503|临时不可用/.test(s3.sync.error || ''), s3.sync.error);
  const s3b = await getState();
  check('补取未完成时提交版本仍是 v1、两个停点仍在',
    s3b.committedRevision === 'v1' && s3b.bookmarks.length === 2,
    `committed=${s3b.committedRevision} bm=${s3b.bookmarks.length}`);
  await page.click('tr[data-row-key="v1:v1-seg-A"] button[data-action="play"]');
  const evAKeep = await waitPlaying('after_503_A');
  check('503 后 A 仍可播放（原承诺保持）', evAKeep.currentTimeMs > 100 && evAKeep.currentSha === hashA);

  await page.click('#sync-btn');
  const s4 = await waitState((s) => s.committedRevision === 'v3' && s.sync.phase === 'committed', 'v3 committed', 30000);
  check('v3 重试后提交成功', s4.committedRevision === 'v3');
  check('浏览器侧本次只新下载 v3-seg-B（B2）',
    s4.sync.received.length === 1 && s4.sync.received[0] === 'v3-seg-B'
    && s4.sync.ranges[0]?.segmentId === 'v3-seg-B',
    JSON.stringify({ received: s4.sync.received, ranges: s4.sync.ranges, reused: s4.sync.reused }));
  check('浏览器侧 A、C 标记为复用本地字节（reused）',
    s4.sync.reused.includes('v3-seg-A') && s4.sync.reused.includes('v3-seg-C'),
    JSON.stringify(s4.sync.reused));
  check('v3 提交后本机音频库为 4 段（A/B/C/B2）且仍 ≤ 96 KiB',
    s4.audio.length === 4 && s4.quota.used <= 96 * 1024,
    `count=${s4.audio.length} used=${s4.quota.used}`);

  const s5 = await getState();
  const bmA3 = s5.bookmarks.find((b) => b.audioSha256 === hashA);
  const bmB3 = s5.bookmarks.find((b) => b.audioSha256 === hashB);
  check('A 停点按哈希接续到移位后的 v3-seg-A（段号 3，位置 420ms 保留）',
    bmA3?.match?.status === 'matched' && bmA3.match.segmentId === 'v3-seg-A'
    && bmA3.match.trackNo === 3 && Math.abs(bmA3.match.positionMs - 420) < 200,
    JSON.stringify(bmA3?.match));
  check('B 停点为 needs-confirmation 且指向同段号同字幕的 v3-seg-B',
    bmB3?.match?.status === 'needs-confirmation'
    && bmB3.match.sameTrackSegmentId === 'v3-seg-B'
    && bmB3.match.replacementSha256 === hashB2
    && !bmB3.confirmation,
    JSON.stringify(bmB3?.match));
  const bmText = await page.textContent('#bm-list');
  check('停点面板可见“A 已接续/已按音频内容指纹接续”与“B 等待确认”',
    /接续/.test(bmText) && /待你确认|等待你确认|等待确认/.test(bmText) && /v3-seg-B/.test(bmText),
    bmText.replace(/\s+/g, ' ').slice(0, 400));

  // ---------- 阶段四：实际播放移位后的 A；播放 B 原声音；配额探测 ----------
  say('阶段四：实际播放移位后的 A（新偏移/段号），并从 B 待确认卡片播放旧 B 原声');
  await page.click('tr[data-row-key="v3:v3-seg-A"] button[data-action="play"]');
  const evA3 = await waitPlaying('v3_shifted_A_play');
  const fpA3 = await fingerprintOf(hashA, 'A_v3_shifted');
  const simA3 = levelsSimilarity(fpA3.levels, exp.A.levels);
  check('移位后的 A 在浏览器实际播放且当前哈希就是原 A',
    evA3.currentTimeMs > 100 && !evA3.paused && evA3.currentSha === hashA,
    JSON.stringify({ t: evA3.currentTimeMs, sha: evA3.currentSha?.slice(0, 12), energy: evA3.energyRms }));
  check('移位 A 解码声学指纹与源 A 一致（听到的是恢复的原声）', simA3 >= 0.9,
    `similarity=${simA3.toFixed(3)}`);
  const aRec = s5.audio.find((a) => a.sha256 === hashA);
  check('A 字节来源仍记录为已领原卷 v1（复用而非重新下载）',
    aRec?.origin?.revision === 'v1' && aRec?.origin?.segmentId === 'v1-seg-A',
    JSON.stringify(aRec?.origin));
  const cRec = s5.audio.find((a) => a.sha256 === hashC);
  check('C 字节来源记录为上次下载的中间卷 v2',
    cRec?.origin?.revision === 'v2' && cRec?.origin?.segmentId === 'v2-seg-C',
    JSON.stringify(cRec?.origin));

  const bCard = `[data-bm-id="${bmB3.id}"]`;
  await page.click(`${bCard} button[data-bm-action="play-original"]`);
  const evBorig = await waitPlaying('B_original_from_pending');
  const fpB = await fingerprintOf(hashB, 'B_original');
  const simB = levelsSimilarity(fpB.levels, exp.B.levels);
  check('B 待确认卡片仍可播放旧 B 原声音（原承诺保持）且指纹一致',
    evBorig.currentSha === hashB && evBorig.currentTimeMs > 100 && simB >= 0.9,
    JSON.stringify({ sha: evBorig.currentSha?.slice(0, 12), sim: simB.toFixed(3) }));
  const fpB2 = await fingerprintOf(hashB2, 'B2_replacement');
  const simBdiff = levelsSimilarity(fpB.levels, fpB2.levels);
  check('旧 B 与替换 B2 声学上明显不同（不会被误认）', simBdiff < 0.85,
    `B-vs-B2 similarity=${simBdiff.toFixed(3)}`);

  const quota = await page.evaluate(() => window.OralRoom.quotaProbe());
  check('96 KiB 每卷配额守卫生效：超限写入被拒绝', quota.blocked === true, JSON.stringify(quota));
  check('浏览器无未捕获页面错误', report.pageErrors.length === 0, report.pageErrors.slice(0, 3).join(' | '));

  report.stages.before_close = await getState();
  report.browserRequests = (await ctl('/api/scenario/requests')).requests;

  // ---------- 阶段五：关闭浏览器，重开（同一持久化档案），结果可复读 ----------
  say('阶段五：关闭浏览器并重新打开（同一用户档案/IndexedDB），离线复读两种结果');
  await ctx.close();
  await sleep(500);

  const ctx2 = await chromium.launchPersistentContext(PROFILE, browserOpts);
  const page2 = ctx2.pages()[0] || await ctx2.newPage();
  page2.on('pageerror', (e) => report.pageErrors.push('reopen: ' + String(e).slice(0, 800)));
  await page2.goto(BASE + '/', { waitUntil: 'domcontentloaded', timeout: 20000 });
  await page2.waitForFunction(() => window.OralRoom && window.OralRoom.ready === true, null, { timeout: 20000 });
  const s6 = await page2.evaluate(() => window.OralRoom.state());
  report.stages.after_reopen_online = s6;
  check('重开浏览器后提交版本仍是 v3', s6.committedRevision === 'v3', s6.committedRevision);
  const bmA2 = s6.bookmarks.find((b) => b.audioSha256 === hashA);
  const bmB2 = s6.bookmarks.find((b) => b.audioSha256 === hashB);
  check('重开后 A 移位接续结果保留（v3-seg-A/第3段/420ms）',
    bmA2?.match?.status === 'matched' && bmA2.match.segmentId === 'v3-seg-A'
    && bmA2.match.trackNo === 3, JSON.stringify(bmA2?.match));
  check('重开后 B 停点仍是待确认（未被自动确认）',
    bmB2?.match?.status === 'needs-confirmation' && !bmB2.confirmation,
    JSON.stringify(bmB2?.match));
  check('重开后音频字节库仍有 A/B/C/B2 四段', s6.audio.length === 4, `count=${s6.audio.length}`);

  await ctx2.setOffline(true);
  await sleep(400);
  await page2.click('tr[data-row-key="v3:v3-seg-A"] button[data-action="play"]');
  const evAReopen = await page2.waitForFunction(
    () => { const a = document.querySelector('#player'); return a && !a.paused && a.currentTime > 0.05; },
    null, { timeout: 12000 }).then(() => page2.evaluate(() => window.OralRoom.playerEvidence(700)));
  const fpAReopen = await page2.evaluate((h) => window.OralRoom.fingerprint(h), hashA);
  const simAReopen = levelsSimilarity(fpAReopen.levels, exp.A.levels);
  check('重开并离线后仍能实际播放移位后的 A，指纹一致',
    evAReopen.currentTimeMs > 100 && evAReopen.currentSha === hashA && simAReopen >= 0.9,
    JSON.stringify({ t: evAReopen.currentTimeMs, sim: simAReopen.toFixed(3) }));
  const reopenText = await page2.textContent('#bm-list');
  check('重开后界面仍同时显示 A 已接续与 B 待确认',
    /接续/.test(reopenText) && /等待你确认|等待确认/.test(reopenText),
    reopenText.replace(/\s+/g, ' ').slice(0, 300));
  await ctx2.setOffline(false);
  await ctx2.close();

  report.ok = report.checks.every((c) => c.ok);
  report.finishedAt = new Date().toISOString();
  fs.writeFileSync(ARTIFACT, JSON.stringify(report, null, 2), 'utf-8');
  console.log(`\n浏览器核验：${report.checks.filter((c) => c.ok).length}/${report.checks.length} 通过；产物 ${ARTIFACT}`);
  return report.ok ? 0 : 1;
}

main().then((code) => {
  if (code === 2) process.exit(2);
  process.exit(code ?? (report.ok ? 0 : 1));
}).catch(async (err) => {
  report.fatal = String(err && err.stack || err);
  report.ok = false;
  report.finishedAt = new Date().toISOString();
  try { fs.mkdirSync(path.dirname(ARTIFACT), { recursive: true }); } catch { /* ignore */ }
  fs.writeFileSync(ARTIFACT, JSON.stringify(report, null, 2), 'utf-8');
  console.error('BROWSER_CHECK_FATAL', report.fatal);
  process.exit(1);
});
