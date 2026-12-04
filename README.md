# 口述史阅览室 · 听读网页与编目服务

面向口述史阅览室的一套从空目录开发的听读网页 + 编目服务，Python 3.11 标准库实现后端，
原生 ES Module + IndexedDB 实现前端，另附真实 Chromium 端到端核验。

## 运行清单 `.pointwise-runtime.json`（version 1, kind web）

| 入口 | argv | 说明 |
| --- | --- | --- |
| start | `python3 -B -m oralroom serve --host 127.0.0.1 --port 8765` | 常驻编目服务 + 静态网页，打开 http://127.0.0.1:8765/ |
| verify | `python3 -B scripts/verify.py` | 实际走完整业务（协议时间线 + 真实浏览器），失败非零 |
| demo | `python3 -B scripts/demo.py` | 一键演示题面时间线并输出证据 |

执行目录为仓库根目录。所有 Python 代码仅用标准库，支持 Python 3.11（开发环境 3.11.2）。
浏览器核验使用 Node 22 + Playwright Chromium（工具链装在 `.browsertool/`，
缺失时 `verify` 的浏览器阶段会明确失败；`scripts/core_check.mjs` 只依赖 Node 内置能力）。

## 业务模型

- 每卷音频是一个**字节束**（若干段自包含 WAV 的顺序拼接），清单给出每段的
  `[byteStart, byteEnd)`、段号、字幕文本与 **WAV 字节 SHA-256**。
- 网页把音频字节存入 IndexedDB（内容寻址，键为 SHA-256），每卷写入受
  **96 KiB（98304 字节）** 配额保护；播放用本地 Blob URL，离线可用，
  停点/房间状态持久化，关开浏览器后恢复。
- **身份规则**：停点绑定音频内容哈希。段号、时间偏移、字幕相同均不认定为同一声。
  新版本提交后按哈希对账：同哈希即使移位/换段号也自动接续停点；
  哈希不同（声音被换）进入 `needs-confirmation`，必须用户显式确认，
  旧声音字节始终保留可播。
- 同步按段区间发 HTTP `Range`；本地已有同哈希字节的段直接复用
  （可来自已领原卷或上次下载的中间卷），恢复联网后只请求当前版仍缺的字节。

## 题面演示时间线（verify/demo 自动执行）

1. **v1 第一版**：网页领取本卷，完整保存 A、B（合成 WAV，可听辨的不同旋律），
   在 A@420ms、B@310ms 保存停点。
2. **v2 第二版**：字节束布局 `[C, D, E]`；同步只完整收到 C，请求 D 的范围时
   服务端发送半截响应并强制断连（`/api/scenario/phase=v2-partial` 闸门）。
   网页显示“正在同步第二版”，A/B 仍由 v1 本地字节播放；浏览器离线状态下照样播放 A。
3. **恢复，编目台只供 v3**：v3 布局 `[B2, A, C]`——
   - A 字节与 v1 完全相同，但偏移改变、段号 1→3（移位保留）；
   - C 字节与 v2 中间卷收到的 C 相同，偏移再变（被采用）；
   - B 被 B2 替换：v3 第 2 段沿用旧 B 的段号与完全相同字幕，哈希不同。
   首个 v3 范围请求由一次性闸门返回 503，验证“下载未完成原承诺保持”；
   重试时日志证明**只请求 B2 一个区间**（v3 未保存字节），A/C 零请求。
4. 提交 v3 后：移位 A 在真实浏览器播放并通过解码声学指纹比对；
   A 停点接续到 v3-seg-A（第 3 段，位置保留）；B 停点显示“待确认”，
   可播放旧 B 原声、可手动确认换新（脚本化演示不自动确认）。
5. **关闭并重开浏览器**（同一 Playwright 持久化档案 = 同一浏览器 Profile/IndexedDB）：
   v3 提交版本、A 接续结果、B 待确认状态、四段音频字节全部恢复；
   离线仍可播放移位 A。

服务端把每个范围请求（路径、Range 头、解析区间、段 ID、状态、发送字节数、
是否中途切断）写入 `artifacts/requests.jsonl`（verify 用 `artifacts/verify-requests.jsonl`，
demo 用 `artifacts/demo-requests.jsonl`），核验脚本对该日志做字节级断言。

## 目录

```
.pointwise-runtime.json     运行清单（start/verify/demo argv）
oralroom/                   Python 包
  audio.py                  确定性 WAV 合成、SHA-256、声学包络指纹
  catalog.py                v1/v2/v3 世界、字节束、清单
  server.py                 编目 HTTP 服务 + Range + 场景闸门 + 范围日志
  engine.py                 参考客户端与时间线/日志/身份断言
  __main__.py               python -m oralroom serve
scripts/
  verify.py                 verify 入口（编排全部核验）
  demo.py                   demo 入口
  core_check.mjs            前端纯逻辑回归（node）
  browser_check.mjs         真实 Chromium 全流程驱动（Playwright）
web/                        听读网页（原生 ESM）
  index.html / styles.css
  sync-core.js              规划/对账/指纹纯逻辑（与 Node 回归共用）
  db.js                     IndexedDB + 96 KiB 配额
  app.js                    状态机、播放、UI、window.OralRoom 核验 API
artifacts/                  运行产物（报告、日志、浏览器档案，已 gitignore）
.browsertool/               本地 Playwright + Chromium 与免 root 系统库（已 gitignore）
```

## 手工使用

```bash
python3 -B -m oralroom serve --host 127.0.0.1 --port 8765
# 浏览器打开 http://127.0.0.1:8765/
# 场景控制（仅本机）：
curl -X POST localhost:8765/api/scenario/reset
curl -X POST localhost:8765/api/scenario/phase -H 'Content-Type: application/json' -d '{"phase":"v2-partial"}'
curl -X POST localhost:8765/api/scenario/phase -H 'Content-Type: application/json' -d '{"phase":"v3"}'
curl -s localhost:8765/api/scenario/requests
```

## 核验产物

- `artifacts/verify-report.json`：verify 全部检查项与失败明细；
- `artifacts/browser-verify.json`：浏览器阶段每项检查、声学指纹、播放证据、重开前后快照；
- `artifacts/verify-requests.jsonl`：浏览器与协议阶段的范围请求原始日志。
