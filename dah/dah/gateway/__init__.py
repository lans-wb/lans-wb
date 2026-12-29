"""DAH OpenAI 兼容 gateway：把确定性内核暴露成可被 DSH 选中的「模型」。

纯 stdlib、无 LLM；确定性路由段无联网无 sidecar；v0.4.1 的 `knowledge` 路由
按需调用本机 slm sidecar（本地 RAG）与本地 SearXNG（联网兜底，可用 `--no-web` 关闭）：

    python -m dah.gateway --port 8092          # 启动（默认 127.0.0.1:8092）
    python -m dah.gateway --no-web             # 知识路由只用本地 RAG
    dah gateway --probe                        # CLI 入口自测（0=通过）

DSH 的 `llm-pi-ai` provider 用 `api: openai-completions` + `baseURL:
http://127.0.0.1:8092/v1` 即可选中模型：`dah-core`（含 thinking 流）与
`dah-core-brief`（只输出答案）。响应 SSE 满足 pi-ai 解析：
`delta.reasoning_content`（思考）→ `delta.content`（正文）→ `finish_reason:"stop"`
→ `data: [DONE]`。

公开接口：
    serve(config=None, **kwargs) -> None      # 阻塞启动
    GatewayConfig(host="127.0.0.1", port=8092, log_path="", enable_log=True, knowledge_web=True)
    Responder(knowledge_web=True).respond(messages, model=..., reasoning_effort=...) -> Response
    create_server(config) -> GatewayServer     # 测试用：port=0 由系统分配
"""

from __future__ import annotations

from .router import ROUTE_TABLE, Response, Responder, describe_routes
from .server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    GatewayConfig,
    GatewayRequestLog,
    GatewayServer,
    create_server,
    serve,
)

#: gateway 版本（与 DAH 主版本对齐；health/模型信息里展示）。
__version__ = "1.2.0"

__all__ = [
    "__version__",
    "serve",
    "GatewayConfig",
    "GatewayServer",
    "GatewayRequestLog",
    "Responder",
    "Response",
    "create_server",
    "describe_routes",
    "ROUTE_TABLE",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
]
