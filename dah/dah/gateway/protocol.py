"""OpenAI Chat Completions 兼容协议工具（纯 stdlib、零外部依赖）。

OWNED BY teammate: knowledge（task-18）。本模块只做**协议层**的确定性换算：

- 请求侧：把 OpenAI `messages`（content 可为字符串或 `[{type:"text",text:...}]` 数组）
  归一成 `[{role, text}]`，取最后一条 user 文本；
- 响应侧：构造 `chat.completion.chunk`（role / reasoning_content / content / finish）与
  非流式 `chat.completion`，用量按「字符数/4 取整」估算并显式标注为估算；
- 模型清单：`dah-core`（含思考）与 `dah-core-brief`（不含思考）；
- SSE 编解码：`data: {json}\\n\\n` + 末尾 `data: [DONE]`，满足 pi-ai 的
  `delta.reasoning_content` / `delta.content` / `finish_reason` 解析要求。

设计原则：无随机、无时间参与排序；`completion_id` 由请求内容哈希得到（同输入同 id），
只有 `created` 用当前时间（OpenAI 协议字段，不参与任何判断）。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Iterable, Sequence

from ..util import stable_hash

__all__ = [
    "MODEL_IDS",
    "DEFAULT_MODEL",
    "MODEL_DISPLAY_NAME",
    "extract_messages",
    "message_text",
    "last_user_text",
    "system_text",
    "strip_system_reminders",
    "is_injected_user_text",
    "estimate_tokens",
    "is_brief",
    "completion_id",
    "model_list",
    "role_chunk",
    "reasoning_chunk",
    "content_chunk",
    "finish_chunk",
    "completion_payload",
    "error_payload",
    "usage",
    "sse",
    "sse_done",
    "split_content",
    "format_thoughts",
]

#: 对 DSH 暴露的模型 id（顺序即 /v1/models 顺序）。
MODEL_IDS: tuple[str, ...] = ("dah-core", "dah-core-brief")
#: 缺省模型。
DEFAULT_MODEL = "dah-core"
#: 模型选择器展示名。
MODEL_DISPLAY_NAME = "DAH 确定性内核"
#: completion id 前缀。
_ID_PREFIX = "chatcmpl"
#: 正文切片目标长度（字符）。
_CONTENT_PIECE = 160
#: 单条思考在 reasoning_content 中的最大长度（超出截断，不改变语义字段）。
_THOUGHT_DETAIL = 600

#: DSH 注入的 runtime/指令类 user 消息前缀（剥离 `<system-reminder>` 后，strip 再按
#: 小写 startswith 判定）：这些不是用户真实输入，路由时必须跳过。
#: 真实来源（session.v4 可证）：agent-instructions / runtime-context / skill-catalog。
_INJECTED_USER_PREFIXES: tuple[str, ...] = (
    "current runtime context",
    "current working directory",
    "current dsh file policy",
    "lossless user anchors",
    "this is an automatically generated checkpoint",
    "a skill is a reusable set",
    "the following workspace instructions",
    # DSH 桌面端在每个 step 前追加的时间/时区上下文（裸文本 user 消息，不是用户提问）
    "time sampled while preparing turn",
    "browser time zone for this request",
    # 切换模型时 DSH 注入的提示消息（source.kind=model-selection）
    "[model changed:",
)
#: DSH 注入的 `<system-reminder>…</system-reminder>` 段（可多段、可含属性、DOTALL）。
_SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder(?:\s[^>]*)?>.*?</system-reminder\s*>",
    re.DOTALL | re.IGNORECASE,
)
#: 正文按「句子/换行」切片用的原子正则。
_ATOM_RE = re.compile(r"[^\n。！？!?；;]*[。！？!?；;]?|\n")


# ---------------------------------------------------------------------------
# 请求解析
# ---------------------------------------------------------------------------
def message_text(content: Any) -> str:
    """把 OpenAI message.content 归一成纯文本。

    - str：原样；
    - list：拼接 `{type: text/input_text/output_text, text: ...}` 的 text（其它 part 跳过）；
    - dict：取 `text` / `content` 字段；
    - 其它：str() 兜底。
    """

    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("text", "content"):
            value = content.get(key)
            if isinstance(value, str):
                return value
        return ""
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "").lower()
            if kind and kind not in ("text", "input_text", "output_text"):
                continue
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
            elif isinstance(item.get("content"), str):
                parts.append(str(item["content"]))
        return "\n".join(parts)
    return str(content)


def extract_messages(messages: Any) -> list[dict[str, str]]:
    """归一 messages 为 `[{role, text}]`；非法项跳过（不抛异常）。"""

    normalized: list[dict[str, str]] = []
    if not isinstance(messages, (list, tuple)):
        return normalized
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip().lower() or "user"
        text = message_text(item.get("content"))
        normalized.append({"role": role, "text": text})
    return normalized


def strip_system_reminders(text: str) -> str:
    """剥离文本里所有 `<system-reminder>…</system-reminder>` 段（DSH 注入的提醒）。

    DSH 会把工作区指令/技能清单作为额外的 `role=user` 消息注入，真实用户文本可能
    与提醒同条或多条；本函数按标签（DOTALL、多段、可带属性）删除提醒内容。
    """

    return _SYSTEM_REMINDER_RE.sub("", str(text or "")).strip()


def is_injected_user_text(text: str) -> bool:
    """判断一段 user 文本是否是 DSH 注入的 runtime/指令类消息（不是真实提问）。

    这些消息**不一定**包在 `<system-reminder>` 里（例如 `Current runtime context. …`
    是裸文本），因此按「collapse 空白后的小写前缀」命中判定。
    """

    normalized = " ".join(str(text or "").strip().lower().split())
    if not normalized:
        return False
    return any(normalized.startswith(prefix) for prefix in _INJECTED_USER_PREFIXES)


def last_user_text(messages: Any, *, max_chars: int = 8000) -> str:
    """取最后一条「真实用户」文本（跳过 DSH 注入的提醒/runtime 消息）。

    反向遍历 role==user 的消息：
    - 先剥离 `<system-reminder>…</system-reminder>` 段，strip 后非空才作为候选；
    - 候选若命中 DSH 注入前缀（runtime context / 工作区指令 / 技能清单 / 检查点…）
      也跳过，不作为用户输入；
    - 全部 user 消息都是注入/提醒时，回退到最后一条非空原文（不返回空串）。
    """

    items = messages if isinstance(messages, (list, tuple)) else []
    fallback = ""
    for item in reversed(list(items)):
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").strip().lower() != "user":
            continue
        raw = message_text(item.get("content")).strip()
        if not raw:
            continue
        clean = strip_system_reminders(raw)
        if clean and not is_injected_user_text(clean):
            return clean[: max(1, int(max_chars))]
        if not fallback:
            fallback = raw
    return fallback[: max(1, int(max_chars))]


def system_text(messages: Any) -> str:
    """拼接所有 system/developer 消息文本（用于 DSH 内部调用识别）。"""

    items = messages if isinstance(messages, (list, tuple)) else []
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").strip().lower() not in ("system", "developer"):
            continue
        text = message_text(item.get("content")).strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 用量 / 模型
# ---------------------------------------------------------------------------
def estimate_tokens(chars: int) -> int:
    """按「字符数 / 4 向下取整」粗估 token（本机估算，不是真实分词）。"""

    try:
        count = int(chars)
    except (TypeError, ValueError):
        return 0
    return max(0, count // 4)


def usage(prompt_chars: int, completion_chars: int) -> dict[str, int]:
    """OpenAI usage 结构（prompt/completion/total，均来自字符估算）。"""

    prompt_tokens = estimate_tokens(prompt_chars)
    completion_tokens = estimate_tokens(completion_chars)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def is_brief(model: str, reasoning_effort: str = "") -> bool:
    """`-brief` 模型或 reasoning_effort=off 时，不输出 reasoning_content。"""

    if str(model or "").strip().lower().endswith("-brief"):
        return True
    effort = str(reasoning_effort or "").strip().lower()
    return effort in ("off", "none", "disabled", "0", "false")


def completion_id(*parts: Any) -> str:
    """由请求内容哈希出 completion id（同输入同 id，可复现）。"""

    digest = stable_hash(_ID_PREFIX, *parts, length=12)
    return f"{_ID_PREFIX}-{digest}"


def model_list() -> dict[str, Any]:
    """`/v1/models` 响应：两个模型 id + 展示名。"""

    data = [
        {
            "id": "dah-core",
            "object": "model",
            "created": 0,
            "owned_by": "dah",
            "name": MODEL_DISPLAY_NAME,
            "display_name": MODEL_DISPLAY_NAME,
        },
        {
            "id": "dah-core-brief",
            "object": "model",
            "created": 0,
            "owned_by": "dah",
            "name": f"{MODEL_DISPLAY_NAME}（简要）",
            "display_name": f"{MODEL_DISPLAY_NAME}（简要）",
        },
    ]
    return {"object": "list", "data": data}


# ---------------------------------------------------------------------------
# chunk 构造
# ---------------------------------------------------------------------------
def _created() -> int:
    return int(time.time())


def _chunk_base(model: str, request_id: str, created: int) -> dict[str, Any]:
    return {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": int(created),
        "model": str(model),
        "choices": [],
    }


def role_chunk(model: str, *, request_id: str, created: int) -> dict[str, Any]:
    """首个 chunk：带 role=assistant（pi-ai 依赖它识别消息开始）。"""

    payload = _chunk_base(model, request_id, created)
    payload["choices"] = [
        {"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}
    ]
    return payload


def reasoning_chunk(model: str, text: str, *, request_id: str, created: int) -> dict[str, Any]:
    """思考 delta（pi-ai 读 delta.reasoning_content 作为 thinking）。"""

    payload = _chunk_base(model, request_id, created)
    payload["choices"] = [
        {"index": 0, "delta": {"reasoning_content": str(text)}, "finish_reason": None}
    ]
    return payload


def content_chunk(model: str, text: str, *, request_id: str, created: int) -> dict[str, Any]:
    """正文 delta（pi-ai 读 delta.content 作为文本）。"""

    payload = _chunk_base(model, request_id, created)
    payload["choices"] = [{"index": 0, "delta": {"content": str(text)}, "finish_reason": None}]
    return payload


def finish_chunk(
    model: str,
    *,
    request_id: str,
    created: int,
    usage_payload: dict[str, int],
) -> dict[str, Any]:
    """末 chunk：finish_reason=stop + usage（pi-ai 缺 finish_reason 会报错）。"""

    payload = _chunk_base(model, request_id, created)
    payload["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
    payload["usage"] = dict(usage_payload)
    return payload


def completion_payload(
    model: str,
    content: str,
    *,
    request_id: str,
    created: int,
    usage_payload: dict[str, int],
) -> dict[str, Any]:
    """非流式 chat.completion 响应。"""

    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(created),
        "model": str(model),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": str(content)},
                "finish_reason": "stop",
            }
        ],
        "usage": dict(usage_payload),
    }


def error_payload(message: str, *, error_type: str = "invalid_request_error") -> dict[str, Any]:
    """OpenAI 风格错误体。"""

    return {"error": {"message": str(message), "type": str(error_type)}}


# ---------------------------------------------------------------------------
# SSE 编码 / 正文切片 / 思考格式化
# ---------------------------------------------------------------------------
def sse(payload: dict[str, Any]) -> bytes:
    """一条 SSE 事件（`data: {json}\\n\\n`，UTF-8 不转义中文）。"""

    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return f"data: {text}\n\n".encode("utf-8")


def sse_done() -> bytes:
    """结束标记 `data: [DONE]\\n\\n`。"""

    return b"data: [DONE]\n\n"


def split_content(text: str, *, limit: int = _CONTENT_PIECE) -> list[str]:
    """按段落/句子把正文切成若干 delta 片段（拼接后等于原文，确定性）。"""

    value = str(text or "")
    if not value:
        return []
    atoms = [match.group(0) for match in _ATOM_RE.finditer(value) if match.group(0)]
    pieces: list[str] = []
    buffer = ""
    for atom in atoms:
        if len(atom) > limit * 2:
            if buffer:
                pieces.append(buffer)
                buffer = ""
            for start in range(0, len(atom), limit):
                pieces.append(atom[start: start + limit])
            continue
        if buffer and len(buffer) + len(atom) > limit:
            pieces.append(buffer)
            buffer = atom
        else:
            buffer += atom
    if buffer:
        pieces.append(buffer)
    return pieces


def format_thoughts(thoughts: Sequence[dict[str, Any]], *, max_detail: int = _THOUGHT_DETAIL) -> list[str]:
    """把 [{title, detail}] 思考项格式化成 `【步骤 N】title：detail` 行。

    思考流是给前端 reasoning 区域逐行展示的，内部换行统一压成空格（保持单行可读）。
    """

    lines: list[str] = []
    for index, thought in enumerate(thoughts or [], start=1):
        if not isinstance(thought, dict):
            continue
        title = " ".join(str(thought.get("title") or "").split())
        detail = " ".join(str(thought.get("detail") or "").split())
        if len(detail) > max_detail:
            detail = detail[: max(0, max_detail - 1)] + "…"
        lines.append(f"【步骤 {index}】{title}：{detail}")
    return lines
