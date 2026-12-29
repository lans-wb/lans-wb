# 把 DAH 当「模型」用（DSH provider 注册）

> **一句话**：DSH 的「模型」只是一个**说 OpenAI 协议**的 HTTP 端点（`api: openai-completions`），
> 所以 DAH 的确定性 gateway 可以被注册成 provider、出现在 DSH 模型选择器里；但它**不是 LLM**，
> 推理过程不调用任何模型，只是把 DSH 的对话请求路由到 DAH 的确定性模块
> （`reason` / `spec` / `planner` / `design` / 反思经验 / 本地 RAG …）并流式返回。
>
> 端口：`http://127.0.0.1:8092/v1`（若该端口被其它服务占用，换空闲端口并同步 provider 配置即可）。
> 模型 id：`dah-core`（思考可见）、`dah-core-brief`（只出结论）。
>
> **v0.4.1**：修复「在 DSH 里问它，它只重复我说的话」——根因是 title 路由误命中
> （DSH 系统提示里的 MCP 工具说明含 `title/tags/...`，旧实现只要 system 出现 `title` 就进标题路由，
> 把用户问题当标题原样返回）。详见 §5.1。同时新增 `knowledge` 路由：知识型问题走
> **本地 RAG（slm sidecar，T0/T1/T2）+ 可选联网线索**，答案带出处；仍然不调 LLM。

---

## 1. 它为什么能出现在「模型选择器」里？

DSH 的 `llm-pi-ai` 插件把每个 provider 都当成「OpenAI 兼容服务」：

```
DSH 模型选择器
   └─ llm-pi-ai provider: dah-core
        └─ HTTP POST http://127.0.0.1:8092/v1/chat/completions
             └─ DAH gateway（确定性路由，无模型推理）
                  ├─ 读上下文 / 意图门控 intent
                  ├─ reason（失败归因 / 规格评审 / 风险登记 / 多准则决策）
                  ├─ spec / planner / design / lesson / experience
                  ├─ knowledge（本地 RAG；无相关证据时可联网给线索）
                  └─ SSE 流式返回：reasoning_content（思考步骤）+ content（结论）
```

- `dah-core`：把「思考过程」放进 `reasoning_content`（DSH 会折叠展示），`content` 是结论；
- `dah-core-brief`：`reasoningEfforts: false`，只返回结论，适合日常问答/出报告；
- 两者共享同一个确定性内核，只是输出风格不同。

**与 MCP 工具模式的区别**：

| 模式 | 谁在调用 | DAH 的角色 | 在 DSH 里的形态 |
|---|---|---|---|
| **MCP 工具模式**（已装） | DSH 里的 LLM | 被 LLM 调用的**工具服务器** | 模型下拉框不变；会话里出现 `mcp__dah__*` 工具 |
| **模型模式**（本文档） | DSH 直接把请求发给它 | 直接充当**回答者** | 模型下拉框出现 `DAH Core（思考可见）` / `DAH Core Brief（只出结论）` |

两种模式可共存：需要 LLM 的自由生成时用普通模型 + DAH 工具；需要确定性结论/归因/规格/计划时直接选 DAH Core。

---

## 2. 安装 / 检查 / 回滚

脚本：`scripts/install_model.py`（纯标准库，幂等、带备份、文本级插入不重排 YAML）。
默认目标：`~/.dsh/profiles/desktop/cordis.patch.yml`；可用 `--patch PATH` 或环境变量
`DSH_PROFILE_PATCH` 覆盖（headless profile / 测试用）。

```powershell
cd <repo-root>

# 1) 预览（只打印将插入的 provider YAML 片段，供人工核对）
<slm2-root>\.venv\Scripts\python.exe scripts\install_model.py --print-block

# 2) 检查（不写文件）：配置结构 + YAML 可解析 + gateway /v1/models 是否含双模型
<slm2-root>\.venv\Scripts\python.exe scripts\install_model.py --check
#    输出 JSON：{ok, patch, installed, yaml_backend, checks:[{name,ok,detail}], gateway:{...}}
#    退出码：0=全部通过，1=有检查项失败（gateway 未启动时该项失败、其它项照常输出）

# 3) 安装（备份 → 在 `- id: llm-pi-ai` 的 providers: 下插入标记段 → 自动跑一次 --check）
<slm2-root>\.venv\Scripts\python.exe scripts\install_model.py --install

# 4) 回滚
<slm2-root>\.venv\Scripts\python.exe scripts\install_model.py --remove
#    或直接用备份覆盖：cordis.patch.yml.bak-dah-model-YYYYmmdd-HHMMSS
```

安装后的文件片段（provider 键缩进 6 空格，由 `providers:` 的缩进 +2 动态对齐）：

```yaml
    providers:
      # >>> dah-model（由 scripts/install_model.py 管理；删除本标记段即可回滚）
      dah-core:
        displayName: DAH 确定性内核（本地，非 LLM）
        api: openai-completions
        baseURL: http://127.0.0.1:8092/v1
        headers:
          Authorization: Bearer dah-local
        compat:
          maxTokensField: max_tokens
          supportsDeveloperRole: false
        models:
          - id: dah-core
            name: DAH Core（思考可见）
            contextWindow: 262144
            maxTokens: 8192
            input:
              - text
            reasoningEfforts:
              "off":
              high: high
          - id: dah-core-brief
            name: DAH Core Brief（只出结论）
            contextWindow: 262144
            maxTokens: 8192
            input:
              - text
            reasoningEfforts: false
      # <<< dah-model
```

**重启 DSH 后**模型选择器才会出现这两个模型（脚本不会自动重启用户 DSH）。选择
「DAH Core（思考可见）」即进入模型模式。

退出码约定：`0` 成功/已就绪；`1` 检查未通过；`2` 配置/锚点错误；`3` 已安装（拒绝重复插入，先 `--remove`）。

---

## 3. 它能回答什么 / 不能回答什么

**能**（确定性规则/模板/离线数据，答案可复现、可引用证据）：

- 失败归因（`reason(mode=failure)`：错误分类、根因候选、探针建议）；
- 规格评审 / 计划风险登记 / 多准则决策（`reason(mode=spec|risk|decision)`）；
- 需求澄清与 SPEC 草稿（intent/clarify/spec：缺哪些维度和问题）；
- 设计系统建议（`design`：复用 dsh-ui-ux-pro-max 离线库，给风格/调色板/字体/UX 规则）；
- 经验/反思检索（`lesson` / `experience`）、能力边界说明（`capability`）；
- 大项目状态/断点/影响面（`bigproject_*`）；
- **知识型问题（v0.4.1）**：本地 RAG 检索（slm sidecar，T0/T1/T2 正式库）→ 命中则给
  「证据条目 + 原文摘录 + 出处」；本地无相关证据时（且未用 `--no-web`）再走本地 SearXNG
  给标题/URL/摘要线索，并明确标注 T3 未跨源验证。**不生成语义答案，只做证据摘录与去噪。**

**不能**（会明确说明能力边界，不假装会）：

- 通用闲聊、创作、任意代码生成（RAG 只回答「资料里有的」）；
- 百科式常识问答的「理解/推理」：知识路由只给检索证据，不替你做归纳推理；
- 图像输入（gateway 只接受文本 `input: [text]`；视觉能力走 MCP `computer`/`visual` 工具）；
- 工具自主编排（模型模式下它只回答问题，不会替你调用 MCP 工具）。

**为什么**：DAH 的内核是纯 Python 规则/模板/离线数据，没有参数化知识；
它的价值是「确定性、可审计、可复现」，而不是「知识广度」。

---

## 4. 安全边界

- gateway 只监听 `127.0.0.1:8092`，不对外网暴露；
- 不调用任何外部 LLM/云 API；确定性路由段全程本地；
- 知识路由默认「本地 RAG（本机索引）优先」，只有本地没有相关证据时才走本机 SearXNG
  （`127.0.0.1:8888`）拿线索，可用 `--no-web` 完全关闭联网；
- 请求日志只保留截断文本（用于排查），不持久化完整对话；
- provider 里的 `Authorization: Bearer dah-local` 只是 pi-ai `openai-completions` 的占位凭据
  （不是真实密钥，请勿复用）。

---

## 5. 故障排查

| 现象 | 排查 |
|---|---|
| `--install` 退出码 3 | 已安装过：先 `--remove` 再装（或直接改标记段） |
| `--install` 退出码 2 | 找不到 `- id: llm-pi-ai` / `providers:`；确认 profile 版本未被其它安装器改写 |
| `--check` 的 `gateway_models` 失败 | DAH gateway 没启动（先启动监听 8092 的 gateway），或端口被其它服务占用（响应 ids 不是 `dah-core`/`dah-core-brief`） |
| 端口占用 | `Get-NetTCPConnection -LocalPort 8092` 查 PID；被占用时换空闲端口并同步改 provider 的 `baseURL` |
| 装完模型选择器不出现 | DSH 需要重启（关闭再打开桌面应用或重启 dsh web 进程）；确认改的是当前 profile 的 `cordis.patch.yml` |
| YAML 解析失败（`--check` 的 `yaml_parse`） | 脚本优先用 PyYAML；缺失时用 profile 的 Node `yaml`；两都不可用会明确报错 |
| **回答 = 重复我的原话** | v0.4.0 的 title 路由误命中（见 §5.1）：升级到 v0.4.1 并**重启 gateway 进程**（旧进程不会热更新代码） |
| 知识问题回答「没查到可靠依据」 | 本地 RAG 没有相关语料或关键词不匹配：`knowledge_ingest` 入库 / 换更具体的术语；联网兜底只给线索，不做语义总结 |
| 回滚 | `--remove`（自动备份），或用 `cordis.patch.yml.bak-dah-model-<时间戳>` 覆盖还原 |

---

## 5.1 「只重复我说的话」根因与修复（v0.4.1）

**现象**：在 DSH 里选 `DAH Core` 问短问题，回答就是你自己的原话（例如问
「这样，你能帮我解道数学题吗」，回答也是这句）。

**根因**（真实会话 `session.v4.jsonl.zstd` + `data/gateway_requests.jsonl` 可证）：

1. DSH 的系统提示有 13k+ 字符，其中 MCP 工具说明里有一句
   `…返回 title/tags/kind/path/score/text 可参考实现…`；
2. 旧 `title` 路由只要 **system 里出现 `title`** 且 user 文本 ≤400 字就命中，
   然后 `_derive_title` 直接截取用户原话 → 原样回显；
3. DSH 的标题生成请求把「人类消息」放在 JSON 数组里
   （`[{"seq":20,"text":"你好，请问你能干什么"}]`），旧实现却从整段指令派生标题，
   真实标题变成 `Generate the session title fr…`。

**修复**：

- `title` 只认 DSH 标题请求的**专用短语**（`create a concise title` /
  `Generate the session title…`），并从 JSON 里取第一条 `text` 派生标题
  （剥离问候/请求前缀，≤16 字）；
- `compact` 只认 `<conversation>` / `# Conversation` / `## Progress So Far`
  等结构标记（或用户明确说“总结/摘要”）；
- 补充跳过 DSH 注入的 `[model changed: …]`、`Time sampled while preparing turn …`
  两条裸文本 user 消息；
- 新增回归测试：真实 DSH system 片段 + 真实标题请求 shape + HTTP 黑盒。

**自测**：

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe -m pytest tests\test_gateway.py -q
<slm2-root>\.venv\Scripts\python.exe scripts\e2e_model.py        # DSH headless 真实端到端
```

---

## 6. 性能（本机实测，2026-11-18，Windows + loopback，非 LLM）

| 指标 | 数值 |
|---|---|
| gateway 首字延迟（TTFT，`dah-core` 首个 SSE 事件，失败归因 prompt） | P50 **≈1.2 ms** |
| `dah-core` 完整回答耗时（失败归因，含 7 步思考） | P50 **≈1.3 ms**（首次调用含模块导入约 12~28 ms） |
| `dah-core` 完整回答耗时（规格/设计类，规则链更长） | P50 **12~15 ms** |
| `/v1/models` 健康检查 | P50 **0.70 ms** / P95 **11.8 ms** |
| 连续请求吞吐（capability prompt，4 workers，本地 loopback） | **≈1340 req/s** |
| 知识路由：本地 RAG 命中（热调用，含相关性过滤） | P50 **≈0.3–0.6 s**（首次含 sidecar 启动约 1.5–3 s） |
| 知识路由：本地无证据 → 联网兜底（2 组查询 + 过滤） | **≈0.4–2.8 s**（取决于 SearXNG 缓存/网络） |
| DSH headless 端到端（模型选择 → 请求 → 流式返回 → 会话完成） | **1.1~1.3 s**（含 DSH agent 启动/标题生成；gateway 侧 28 ms） |

> 数据来自 `data/bench/model_e2e.json` 与 `scripts/bench_gateway.py` 的实测（urllib 同步请求），
> 受机器负载影响；DAH 没有模型推理，延迟主要来自规则链/离线路由，通常远低于 LLM。
> 注意：`dah-core` 的思考步与正文是**确定性字段转写 + 模板组装**，不是逐 token 生成；
> 流式只是按段落切分发送，不代表推理耗时。

---

## 7. 相关文档

- `docs/DSH.md`：DAH 作为 MCP server 的安装与 23 个工具清单（工具模式）；
- `docs/REASONING.md`：`reason` 规则引擎细节；
- `docs/VISION.md`：`design` / `visual` 能力边界；
- `scripts/install_model.py`：provider 安装/检查/回滚实现（--print-block 可查看片段）；
- `scripts/e2e_model.py`：DSH headless 真实端到端验证（模型选择 → gateway → 思考+答案）；
- `dah/gateway/knowledge.py`：知识路由（本地 RAG + 相关性过滤 + 联网兜底）实现与判定规则；
- `data/bench/model_e2e.json`：最近一次端到端报告。
