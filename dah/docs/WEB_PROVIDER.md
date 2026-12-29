# DAH 作为 DSH 的 web provider（契约文档）

> 目标：让 DSH 的 `web_search` / `web_fetch` **执行时走 DAH**，模型看到的工具名/参数/输出格式完全不变。
> 这样"优先用 DAH 联网"不再依赖模型记得，而是**结构性事实**。
> 创建：2026-12-08。Owner：Lead。

## 0. 为什么这样做（已核实的事实，不是猜测）

DSH 的 web 能力是**可替换的 provider 接缝**，证据是 asar 内源码：

- `@deepseek-ai/dsh-web/lib/index.js` — `ctx.web` 服务，注册/选择 provider：
  `registerSearchProvider` / `registerFetchProvider`；配置 `searchProvider` / `fetchProvider`
  （或环境变量 `DSH_WEB_SEARCH_PROVIDER` / `DSH_WEB_FETCH_PROVIDER`）**固定**选谁。
- `@deepseek-ai/dsh-tool-web/lib/index.js` — `web_search` / `web_fetch` 两个模型可见工具，
  **只做 schema/校验/格式化**，"never provider selection or network access"，一律经 `ctx.web`。
- 默认插件行（`@deepseek-ai/dsh-base/cordis.patch.yml` L467-490）：
  ```yaml
  - id: web        config: {searchProvider: deepseek-official, fetchProvider: http}
  - id: web-search-deepseek   config: {apiKeyEnv: DEEPSEEK_API_KEY}
  - id: web-fetch-http
  - id: tool-web   config: {fetch: true, searchTimeoutMs: 60000}
  ```
- 用户 patch 文件 `~/.dsh/cordis.patch.yml` 在最后应用，**按 id 覆盖整行 config（不 merge）**。

内置 `http` fetch provider 的三个结构性病灶（源码 `dsh-web-fetch-http/lib/index.js`）：

| 病灶 | 后果 |
|---|---|
| UA 固定 `deepseek-harness/0.0.1`，无浏览器 UA 兜底 | 大量站点按爬虫 403（知乎/CSDN/微信等） |
| **拒绝跨域重定向**（`isSameOrigin` 不通过就 `WEB_REDIRECT_BLOCKED`） | http→https、短链、镜像跳转、`/old`→`/new` 全部直接失败 |
| content-type 只收 `text/*` + json/xml | PDF/图片/zip 报 `WEB_UNSUPPORTED_CONTENT_TYPE` |

内置 `deepseek-official` search provider 是一次 Anthropic Messages 调用 + 服务端 web_search 工具，
质量取决于 DeepSeek 返回，本机无法调优先级/站点权重/中文试卷类垂直源。

→ 所以换 provider 是**唯一能保证走 DAH** 的办法；改工具描述只是"建议模型"，覆盖不了。

## 1. 组件

```
模型 → web_search/web_fetch (tool-web, 不变)
      → ctx.web (dsh-web 服务, 不变)
      → [dah] provider  ← 新增：~/.dsh/plugins/dah-web.js
      → POST http://127.0.0.1:8093/dispatch  ← 新增：dah/serve.py
      → toolgroup.dispatch()  （DAH 现有 32 action 分发器，复用，不改语义）
```

## 2. `dah/serve.py` HTTP 契约（T1 实现）

只监听 `127.0.0.1`。`ThreadingHTTPServer`（stdlib）。启动即预热 `import dah.toolgroup`。

### 2.1 `GET /health`

```json
{"ok": true, "service": "dah-serve", "version": "1", "actions": 32,
 "pid": 12345, "fingerprint": "…", "uptime_s": 12.3, "requests": 4}
```
- 无鉴权（本机探活）。
- 用于 provider 判断"要不要 spawn"。

### 2.2 `POST /dispatch`

请求头：`content-type: application/json`、`x-dah-token: <token>`

```json
{"action": "net", "task": "", "params": {"sub": "search", "query": "x"}, "budget_tokens": 4000}
```

响应（永远 HTTP 200，除非 token 错/JSON 坏）：

```json
{"ok": true, "payload": { …toolgroup.dispatch() 原样返回的 dict… }}
```

- `payload` 必须是**完整** dispatch 结果（含 `ok` / `key` / `evidence` / `data` / `next` / `error`）。
- 序列化用 `json.dumps(..., ensure_ascii=False, default=str)`：dispatch 结果里可能有
  `Path`/`datetime`/`set`，`default=str` 兜住即可，**不许因为序列化失败返回 500**。
- token 错 → `401 {"ok": false, "error": "bad token"}`。
- JSON 坏 / 方法不对 → `400/405`。
- 服务端异常必须捕获 → `{"ok": false, "error": "<异常类: 消息>"}`，**不要**让客户端裸连断。

### 2.3 token

- 首次启动生成 `data/serve_token.txt`（32 字节 hex，`secrets.token_hex(16)`）；
  已存在就复用。文件权限尽力设 0600（Windows 上跳过）。
- 客户端从同一个文件读。**不要**把 token 打进日志。

### 2.4 CLI

```
python -m dah.serve [--port 8093] [--host 127.0.0.1] [--quiet] [--print-token] [--stop]
```
- `--quiet`：不逐请求打日志。
- 日志：`data/serve_requests.jsonl`，每行 `{ts, action, sub, ok, ms}`，**不落 params 全文**
  （可能有长 query），只落 `chars`。
- `--stop`：读 `data/serve.pid` 发信号退出（Windows 用 `os.kill(pid, signal.SIGTERM)` 不可靠，
  改为 pid 文件 + 检查端口；简单方案：写 pid 文件，`--stop` 用 `taskkill /PID` 或直接跳过）。
  **如果 `--stop` 不可靠就只写 pid 文件，别硬造。**
- `run.bat serve` 加一个入口（与现有 `dah on/off` 风格一致）。

## 3. DAH 侧需要的两个参数（T1 一并改）

### 3.1 `net sub=search` 支持多 query

现状：`net sub=search` 只吃单个 `query`。内置 `web_search` 一次能吃 4 个 query 并发。
若 DAH 只能单 query，"DAH 优先"就会让模型多发 3 次调用 → 反而更慢更贵。

要求：
- 新增可选 `queries`（list[str]，≤4）或 `query` 里用 `|` 分隔？**不要**用分隔符，用 `queries` 数组。
- 与 `query` 同给时：`queries` 优先，`query` 忽略（并在 `key` 里说明）。
- **并发执行**（`concurrent.futures.ThreadPoolExecutor`，≤4），每个 query 复用现有单 query 路径。
- 合并：按 rank 轮转（round-robin）去重 URL 后取前 `limit`（与 DSH `mergeSearchResults` 同语义）。
- 结果 `data` 里加 `per_query: [{query, results: n, elapsed_ms, errors}]`，并在 `key` 里
  每个 query 一小节列出（模型要能看出"哪组词没捞到"）。
- `limit` 语义：总条数上限（默认 6，最大 15）。
- 单 query 行为**完全不变**（回归测试守住）。

### 3.2 `net sub=html` 支持 `full=true`

现状：成功时 `data.text` 被切到 3000 字（为省模型上下文）。provider 需要完整正文。

要求：
- `params.full=true`（flag）时：`data.text` **不切**，上限 `MAX_FULL_TEXT_CHARS = 200_000`，
  超出则切并在 `data.truncated=True`。
- 默认（不传 `full`）行为**完全不变**（仍 3000）。
- 模型可见的 `key`/显示块不受影响（仍按 budget 截断）。

## 4. `~/.dsh/plugins/dah-web.js` 字段契约（T2 实现）

Cordis 插件模块，ESM（`export const name/inject/apply`），**不 import 任何 `@deepseek-ai/*` 包**
（避免 asar 内解析问题），只用 Node 内置：`node:http`、`node:fs`、`node:path`、`node:child_process`。

```js
export const name = "dah-web";
export const inject = ["web"];
export const Config = { /* 见下 */ };
export function apply(ctx, config) { … }
```

### 4.1 注册

```js
ctx.web.registerSearchProvider(searchProvider);
ctx.web.registerFetchProvider(fetchProvider);
```

provider 形状（已核实）：

```js
// search
{ id: "dah", available(): boolean, ready?(llmProvider?): Promise<boolean>,
  async search({query, maxResults}, signal) -> {content?, sources: [{url,title?,snippet?,summary?,publishedAt?}], truncated: boolean} }

// fetch
{ id: "dah", available(): boolean,
  async fetch({url}, signal) -> {url, statusCode: integer, body: {kind:"html"|"text", content}, truncated: boolean} }
```

- `id` 必须是 `"dah"`（配置里 pin 的就是它）。
- `available()` 永远 `true`（能不能跑在调用时才知道，内部有回退；返回 false 会导致
  `WEB_PROVIDER_CONFIGURED_UNAVAILABLE` 让工具直接不可用）。

### 4.2 映射表

**search ← `net sub=search`**

| DSH 字段 | 来源 |
|---|---|
| `sources[].url` | `payload.data.results[].url`（**不截断**） |
| `sources[].title` | `…title` |
| `sources[].snippet` | `…snippet`（可能为空，空则不带该字段） |
| `content` | 无（DAH 不做摘要；**不要**把 key 行拼成 content，会污染引用） |
| `truncated` | `len(results) >= maxResults` 或 `data.per_query` 里有 errors |

`maxResults` 传进 DAH `limit`（clamp 1..15）。
`query` 传 `query`；DSH 多 query 是 tool-web 自己并发调多次 `ctx.web.search`，
所以 **provider 侧不需要处理多 query**（它每次收到一个 query）。← 这点很重要，别做重复并发。

`payload.ok === false` → 抛 `Error`，消息里带 `payload.error` 与 `next`（tool-web 会转成工具错误）。

**fetch ← `net sub=html`（回退 `net sub=get`）**

| DSH 字段 | 来源 |
|---|---|
| `url` | `data.final_url`（无则用请求 url） |
| `statusCode` | `data.status`（整数；`0` 也照返回） |
| `body.kind` | 固定 `"text"`（DAH 已做正文提取；**不要**返回 `html`，否则 tool-web 会再 turndown 一次） |
| `body.content` | `data.text`（`full=true` 取到的完整正文；非空） |
| `truncated` | `data.truncated === true` 或 `chars > content.length` |

- 非 2xx：DAH 的 `html` 会 `ok=false`。此时**回退一次 `net sub=get`** 拿原始响应
  （`data.status` + `data.text`/`data.body`），按 2xx 之外的语义正常返回 statusCode（不抛），
  因为 DSH 约定"non-2xx 是结果不是异常"。若 `get` 也拿不到状态，才抛。
- PDF/二进制：`html` 会 `ok=false`（`binary-not-html`）→ 用 `net sub=get` 拿到 status +
  文本（可能为空），`body.kind="text"`、content 用可读的说明文字（如 `[binary content omitted]`）。
- 正文 0 字：抛 `Error`（诚实失败），消息带 DAH 的 `reason`/`next`。

### 4.3 回退（必须有，且必须可测）

两个 provider 都要：DAH 不可用/失败 → 委托给**已注册的同类内置 provider**，永不让 web 工具彻底坏。

```js
const fallback = ctx.web.searchProviders?.get("deepseek-official"); // fetch: .fetchProviders?.get("http")
try { return await callDah(...); }
catch (err) { if (fallback?.available?.()) return await fallback.search(req, signal); throw err; }
```

- 注意 `ctx.web.searchProviders` / `fetchProviders` 是 **public 字段**（Map），已核实。
- **防止递归**：只在 `id !== "dah"` 时取。
- 回退发生时写日志一行 `data/web_provider.log`：`{ts, op, phase:"fallback", reason, url|query}`。
- 回退结果**原样返回**，不要改字段（模型看到的是内置 provider 的输出，符合预期）。

### 4.4 连接 DAH

1. 先 `GET /health`（timeout 800ms）。通 → 用。
2. 不通 → **spawn 一次**：
   ```
   spawn(pythonExe, ["-m", "dah.serve", "--quiet"], {cwd: repoRoot, detached: true, stdio: "ignore", windowsHide: true}).unref()
   ```
   然后轮询 `/health` 最多 8s（250ms 间隔，指数退避到 1s）。
3. 仍不通 → 走 4.3 回退。
4. **spawn 去抖**：模块级 `let spawning = null`，并发调用共用同一个 Promise；失败后 30s 内不再重试。
5. 端口也要走同一套探测（先读 `data/serve_port.txt`？**不要**引入新状态文件：
   端口由 Config 给，默认 8093）。

### 4.5 Config（cordis 里给）

```js
export const Config = {
  port: { type: "number", default: 8093 },
  python: { type: "string", default: "<slm2-root>\\.venv\\Scripts\\python.exe" },
  repo: { type: "string", default: "<repo-root>" },
  searchTimeoutMs: { type: "number", default: 25000 },
  fetchTimeoutMs: { type: "number", default: 25000 },
  autoSpawn: { type: "boolean", default: true },
  log: { type: "boolean", default: true }
};
```

- 超时用 `AbortSignal.timeout()` 或手写 `setTimeout` + abort，**必须尊重**外部 `signal`
  （外部 abort → 立刻返回/抛 `AbortError`）。
- 总超时要比 `tool-web` 的 `searchTimeoutMs: 60000` 小，留回退余量。

### 4.6 自检（T2 必须提供，且 Lead 会跑）

```
node "<user-home>\.dsh\plugins\dah-web.js" --selftest
```

- 用 mock `ctx`：`{ web: { registerSearchProvider(p){...}, registerFetchProvider(p){...},
  searchProviders: new Map([["deepseek-official", fake]]), fetchProviders: new Map([["http", fake]]) } }`
- 真实跑：`search({query:"sqlite wal"})`、`fetch({url:"https://example.com"})`、
  `fetch({url:"https://example.com/x.pdf"})`（走非 2xx/二进制路径）、DAH 关掉时的回退路径
  （`port` 指向死端口）。
- 断言：字段齐全、类型对（`statusCode` 是整数、`truncated` 是 bool、`sources[].url` 是 http(s)）。
- 打印 `RESULT: PASS n/n`，全过退 0，否则退 1。

### 4.7 开关脚本（T2 提供，Lead 执行）

- `python data/dsh_web/enable.py`：**幂等**地在 `~/.dsh/cordis.patch.yml` 末尾
  （`# opencode-console:end` **之后**，那个块会被 opencode sync 覆盖）追加：
  ```yaml
  # dah-web:start
  - {"insert":[{"id":"dah-web","name":"<user-home>\\.dsh\\plugins\\dah-web.js","config":{"port":8093,"python":"<slm2-root>\\.venv\\Scripts\\python.exe","repo":"<repo-root>"}}]}
  - {"id":"web","config":{"searchProvider":"dah","fetchProvider":"dah"}}
  # dah-web:end
  ```
  已存在 `# dah-web:start` → 先删旧块再写（幂等）。改前备份 `cordis.patch.yml.bak-dahweb-<ts>`。
- `python data/dsh_web/disable.py`：删掉 `# dah-web:start … # dah-web:end` 整块（幂等）。
- **两个脚本都不许碰 `# opencode-console:start/end` 之间的内容。**
- 脚本默认 `--dry-run`，必须显式 `--apply` 才写盘；`--apply` 前先 `yaml.safe_load_all` 校验
  整份文件仍可解析（注意：文件里有 `!!js` 标签，用 ruamel 也不保险 → **改为逐行结构校验**：
  确认每行以 `- ` 开头或为注释/空行；并统计 `- ` 行数与原来一致或只差预期数量）。

## 5. 验收标准（Lead 会逐条查）

| # | 标准 | 怎么验 |
|---|---|---|
| 1 | `python -m dah.serve` 起来，`/health` 正常 | curl / Invoke-RestMethod |
| 2 | `/dispatch` 能跑 net search/html/get，token 错给 401 | 同上 + 负例 |
| 3 | 序列化不炸（含 Path/datetime/中文） | 至少一次 `net sub=search` 中文 query |
| 4 | `net sub=search queries=[...]` 并发、去重、`per_query` 有统计 | pytest |
| 5 | `net sub=html full=true` 返回 >3000 字；不传 full 仍 3000 | pytest |
| 6 | 单 query / 单 url 老行为零回归 | 现有 `tests/test_net*` 全绿 |
| 7 | `node dah-web.js --selftest` PASS，含回退路径 | 跑它 |
| 8 | enable/disable 幂等 + 不碰 opencode 块 + 备份 | 连跑两次比对 |
| 9 | 全量 pytest 绿 | `pytest -o addopts=""` |

## 6. 禁止

- 不许改 `dsh-tool-web` / `dsh-web` 的 schema 或工具描述（保持"模型看到的完全不变"）。
- 不许在 provider 里编造 `content`/`summary`。
- 不许 `available()` 靠网络探测返回 false。
- 不许把 token 或完整 params 写日志。
- 不许改 app.asar。
- 不许在没跑过 selftest 的情况下声称插件可用。
