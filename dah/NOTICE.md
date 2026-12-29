# NOTICE

**DAH — 非 LLM 确定性 Agent 内核（Deterministic Agent Harness）**
Copyright (c) 2026 lans-wb

## 1. 许可

本仓库中的代码与文档（除非另有说明）采用 **MIT** 许可，详见 [`LICENSE`](LICENSE)。

## 2. 不随仓库分发的数据与配置

本公开核心版**不包含**作者的运行数据与本机配置，包括但不限于：

- `data/`（搜索/检索缓存、调用记录、上下文/经验/记忆数据库、工具日志、项目产物、测试样本与临时文件）
- 个人环境配置、本机路径、历史会话、长期记忆
- `skydive/` 等与本项目无关的本地目录
- 任何 API Key、Token、密码或个人凭据

运行时 DAH 会在本地创建 `data/`（默认在仓库根下，可用 `DAH_DATA_DIR` 覆盖）；这些运行数据已被 `.gitignore` 排除。`data/` 中部分开发/审计脚本未包含在公开仓库内。

## 3. 可选依赖（未随仓库分发）

核心包运行只需要 **Python ≥ 3.10 标准库**。以下为可选功能/开发依赖，需自行安装并遵守各自许可：

| 组件 | 用途 |
|---|---|
| `cryptography` | APK 签名（`dah/apk/sign.py`），缺失时相关功能会明确报错 |
| `mcp` | MCP 协议相关验证/集成测试 |
| `PyYAML` | `scripts/install_model.py` 写入 DSH 配置 |
| `pytest` | 运行测试（开发依赖） |
| `zstandard` / `compression`、`pyelftools`、`androguard`、`loguru` 等 | 部分 benchmark / 诊断脚本可选依赖 |

## 4. 可选外部集成（不属于本仓库）

DAH 可以按需对接以下外部组件；它们**不随本仓库分发**，相关代码/数据/服务由使用者自行提供：

- **DSH（DeepSeek Harness）** 及其 MCP / provider 机制；用于把 DAH 作为工具服务或“模型端点”接入。
- **本地 sidecar**（SLM/检索、guard 门禁、pc 屏幕控制）——这些是作者另行维护的项目；本仓库通过 `DAH_GUARD_SIDECAR`、`DAH_SIDECAR_ROOT` 等环境变量可选接入，未配置时 DAH 使用内置降级逻辑。
- **设计系统数据**：DAH 的 `design` 功能可在运行时读取 DSH 插件 `dsh-ui-ux-pro-max` 的离线数据（该插件为 MIT 许可）；本仓库不包含这些数据文件。
- **本地模型/视觉与检索服务**（如 llama.cpp、SearXNG 等）；不可用时相关功能会诚实失败。
- **旧 SLM Workstation**：仅作为工程经验参考，本仓库不包含其代码。

## 5. 测试样本与引用

- 测试与文档中的 `FoliaMobile` APK 路径、示例路径、示例密钥/邮箱（如 `sk-...`、`AKIA...`、`alice@example.com`）均为**测试夹具或示例**，不是真实凭据，也不随仓库分发真实样本。
- 若公开仓库不包含 `data/`，依赖这些本地样本/数据的测试会跳过或需要按测试说明补齐；这是为了确保公开版不携带作者的记录与记忆。

## 6. 使用提示

- DAH 包含可执行代码、文件写入与代码生成/运行能力；请在理解功能后按需使用，避免在不受信任的目录直接运行来路不明的 `SPEC`/脚本。
- 使用外部 API（MCP、搜索服务、模型端点）时请遵守对应服务的条款。
