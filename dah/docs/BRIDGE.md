# 本地能力桥接（`dah/bridge`）：RAG / 联网 / 计算机

> 用户诉求原话：*"能不能调用之前我在SLM里面做的RAG，还有我的联网工具。我觉得联网是个很关键的工具，还有计算机之类的。"*
> 答案：**能，而且不重写、不绕过**——DAH 作为 **MCP client** 直接调你已有的三个本地 sidecar，
> 复用它们的索引、SearXNG、截图与安全策略；DAH 自己只做编排、去重、证据分级与缺口标注。

## 1. 架构

```
DAH（dah.bridge）
  ├─ MCPClientPool ──stdio──> slm_tools.server    (RAG / Web / codebank / code graph / 35 工具)
  │                        ──> guard_server.server (契约/门禁/cleanroom/影响面，7 工具)
  │                        ──> pc_server.server    (屏幕/窗口/键鼠/视觉，12 工具)
  └─ 高层封装：slm.py（RAG 等）/ web.py（研究流水线）/ computer.py（安全封装+审计）
```

- 协议层复用 `dah/mcp/protocol.py`（零依赖 JSON-RPC over stdio），不依赖官方 SDK；
- **长连接复用**：每个 server 只付一次启动（~0.6s），之后热调用 P50 **0.18ms**（fake echo）/
  **0.46ms**（真实 slm ping），远低于 50ms 目标；
- 崩溃自动重启、超时/EOF 处理、stderr 尾部保留、进程树清理；
- sidecar 不可用：返回 `ok=False + error + hint`，**绝不伪造**检索/截图结果。

## 2. RAG（复用你已有的 SLM 索引）

```python
from dah.bridge.slm import rag_search, rag_agent, rag_status, knowledge_ingest, code_pattern
rag_status()                                   # documents=311 / chunks=5349 / vectors=4764 / dim=1024
rag_search("项目门禁 契约 里程碑", top_k=3)     # hits 带 citation E1/E2…，T0/T1 正式库
rag_agent("cleanroom 门禁怎么判定")             # 确定性 Agentic RAG（≤4 步）
code_pattern("JSON 持久化 原子写")              # 本地验证过的代码模式（参考，不是指令）
```

实测：`rag_search` 3 hits（E1/E2 来自 `<slm2-root>\docs\reports\guard-sidecar.md`，E3 来自 `DECISIONS.md`），
耗时 1.3s（含首次启动）；`rag_status` 11.3ms。

## 3. 联网（SearXNG 双索引 + 抓正文 + 跨源一致）

```python
from dah.bridge import web_search, web_fetch, research
web_search(["python dataclasses 用法", "dataclass frozen 性能"])   # 多查询合并去重，T3 线索
web_fetch(["https://docs.python.org/3/library/dataclasses.html"])  # 正文进 T3 隔离区
r = research(["DAH 门禁 cleanroom", "venv 一次性环境"], use_rag=True, fetch_top=2)
```

`research()` 是**确定性研究流水线**（不是让模型总结）：

1. 可选先查本地 RAG（T0/T1）；
2. 多查询 `web_search` 并发 → 按 URL/域名去重；
3. 权威度启发式排序（官方文档/已知域名加权，权重是显式常量）；
4. 抓 top N 正文（受 SSRF/robots/限速/缓存约束）；
5. 句子级事实抽取（含数字/断言）→ **≥2 个独立域名一致**才标 `agreement`；
6. 输出 `sources / findings / gaps / used_rag / cache_hits`，**缺口如实列出**。

实测：2 查询 → 15 来源 / 10 域名 / fetched 2（1 个失败进 gaps）/ findings 6 / agreed 0（诚实标注单源）；
耗时 6.4s，磁盘缓存 `data/bridge/cache/web/*.json`（TTL 默认 3600s，`DAH_BRIDGE_CACHE_TTL` 可覆盖）。

## 4. 计算机（屏幕/窗口/键鼠/视觉 + 安全门）

```python
from dah.bridge.computer import screen_info, window_list, window_focus, screenshot, keyboard_type, vision_inspect
screen_info()          # 1920x1080 / DPI 96 / cursor / monitor 数
window_list()          # 14 个窗口（含前台 hwnd/title）
screenshot()           # 落盘 data/bridge/screenshots/，返回路径
window_focus(hwnd)     # 键盘输入前必须；返回 verified=True 才允许继续
keyboard_type("hello") # 审计日志（内容脱敏）
vision_inspect(...)    # 本地视觉理解
```

安全策略（bridge 层强制，不依赖调用方自觉）：

- 键盘/鼠标前必须 `window_focus` 且 `verified=True`；
- 危险组合键（win+r / win+l / win+e / ctrl+alt+del / alt+f4 / ctrl+shift+esc）默认拒绝，
  仅显式 `allow_dangerous=True` 才放行；
- 所有动作追加 `data/bridge/pc-audit.jsonl`；截图默认存 `data/bridge/screenshots/`。

实测：`window_list` 5~9ms；真实截图 1920×1080 / 106,942 bytes 落盘。

## 5. 与 DSH / 工具注册的关系

| 场景 | 用法 |
|---|---|
| DSH 里直接调 | `mcp__dah__research` / `mcp__dah__computer` / `mcp__dah__bridge_status`（DSH 已有 pc/slm 原生工具，DAH 侧是编排与审计） |
| DAH CLI | `dah research "问题1" "问题2" --rag`、`dah bridge status/tools/call` |
| DAH 工具注册表 | `dah.tools.bridge_registry(workspace)` → 17 个桥接工具（`rag_search/web_search/research/pc_*`） |
| 项目执行器 | `default_registry` 保持 11 个内置工具不变（契约稳定），桥接能力显式按需启用 |

## 6. 边界

- 联网走**本机 SearXNG**（不可用时 sidecar 自动 local-lite 兜底，结果标 `degraded=true`）；
  没有外部搜索 API，不回退云端。
- 网页内容一律 T3 线索：单源不下结论；`research` 的 `agreed` 只统计 ≥2 独立域名一致的断言。
- pc 需要交互式桌面会话（锁屏/无桌面会失败并给 hint）；`vision_inspect` 依赖本地视觉端点。
- 侧车是你的资产：DAH 只读调用，不修改索引/配置。
