"""视觉 QA：截图 → 本地多模态 VLM（llama.cpp 8082）→ 结构化 UI 审查结果。

能力边界（诚实声明，禁止伪造）：
- 截图走 `dah.bridge.computer.screenshot()`（真实落盘 data/bridge/screenshots/）；
- 视觉理解**必须**走 `computer.vision_inspect()` → pc sidecar → 本地 llama.cpp
  OpenAI 兼容端点（默认 http://127.0.0.1:8082/v1，可用 PC_VISION_BASE_URL 覆盖）；
- 端点不可达 / 模型未加载 / 返回空答案（例如 reasoning-only 模型、缺 mmproj 视觉投影）时，
  返回 `ok=False + error + hint`，`answer=""`、`findings=[]`，**绝不编造视觉结论**；
- 不调用任何云端视觉 API。

公开 API：
    capture(path="", region="", hwnd=0) -> dict
        {ok, path, width, height, bytes, error, hint, elapsed_ms}
    open_url(url) -> dict
        {ok, url, opened, error, hint}          # 只允许 http/https
    ui_review(image_path="", question="", timeout_s=90) -> dict
        {ok, answer, findings, model, elapsed_ms, image_path, question, error, hint}
        image_path 为空时先截图（capture）再审查
    capture_and_review(region="", hwnd=0, question="", timeout_s=90) -> dict
        {ok, image_path, answer, findings, model, elapsed_ms, capture, review, error, hint}

findings 抽取是确定性的启发式（分句 + 关键词分类），不依赖模型格式：
每条 {kind, text}，kind ∈ issue/layout/text/suggestion/observation。
"""

from __future__ import annotations

import re
import time
import urllib.parse
import webbrowser
from typing import Any

from . import computer

#: 默认 UI 审查问题（固定文案，保证确定性）
DEFAULT_REVIEW_QUESTION = (
    "请检查这张 UI 截图的视觉质量与可用性问题：布局/对齐/间距、文字可读性、对比度、"
    "遮挡与溢出、主要交互元素是否清晰。用中文列点给出问题与建议。"
)
#: 视觉不可用/空答案时的统一提示（禁止伪造）
VLM_UNAVAILABLE_HINT = (
    "本地视觉模型不可用或未返回文本：检查 llama-server 8082 是否加载多模态模型（含 mmproj）；"
    "可换非 reasoning 模型别名（如 qwen3.5-9b-fast / qwen3.5-4b）或修 PC_VISION_BASE_URL/PC_VISION_MODEL；"
    "禁止伪造视觉结论。"
)
#: findings 分类关键词（确定性启发式）
_ISSUE_HINTS: tuple[str, ...] = (
    "问题",
    "错误",
    "溢出",
    "遮挡",
    "重叠",
    "不一致",
    "对比度不足",
    "截断",
    "拥挤",
    "模糊",
    "缺失",
    "broken",
    "overflow",
    "overlap",
    "misalign",
    "contrast",
    "clipped",
    "inconsistent",
    "missing",
    "hard to read",
)
_LAYOUT_HINTS: tuple[str, ...] = (
    "布局",
    "间距",
    "边距",
    "对齐",
    "网格",
    "留白",
    "列",
    "层级",
    "layout",
    "spacing",
    "margin",
    "padding",
    "grid",
    "alignment",
    "hierarchy",
)
_TEXT_HINTS: tuple[str, ...] = (
    "文字",
    "标题",
    "文案",
    "字体",
    "字号",
    "行高",
    "可读性",
    "text",
    "title",
    "font",
    "font-size",
    "readable",
)
_SUGGESTION_HINTS: tuple[str, ...] = (
    "建议",
    "可以",
    "应该",
    "推荐",
    "考虑",
    "优化",
    "should",
    "could",
    "suggest",
    "recommend",
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*|\n+")
#: 句子内再按逗号/分号拆子句（"对比度不足，建议提高对比度" → issue + suggestion 两条）
_CLAUSE_SPLIT_RE = re.compile(r"[，,；;]\s*")
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.、)])\s*")
_MAX_FINDINGS = 12


# ---------------------------------------------------------------------------
# 截图 / 打开 URL
# ---------------------------------------------------------------------------
def capture(path: str = "", *, region: str = "", hwnd: int = 0) -> dict[str, Any]:
    """截屏并保存到 data/bridge/screenshots/（包装 computer.screenshot，失败不抛异常）。"""
    try:
        raw = computer.screenshot(path=path, region=region, hwnd=hwnd)
    except Exception as exc:  # noqa: BLE001 - 封装层不抛异常
        return _capture_payload(
            ok=False,
            path=str(path or ""),
            error=f"{type(exc).__name__}: {exc}",
            hint="检查 pc sidecar/桌面会话；可用 window_list 确认窗口状态",
        )
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    saved_path = str(raw.get("saved_path") or data.get("path") or path or "")
    return _capture_payload(
        ok=bool(raw.get("ok")),
        path=saved_path,
        width=_to_int(data.get("width")),
        height=_to_int(data.get("height")),
        bytes=_to_int(data.get("bytes")),
        error=str(raw.get("error") or ""),
        hint=str(raw.get("hint") or "") if not raw.get("ok") else "",
        elapsed_ms=_to_int(raw.get("elapsed_ms")),
    )


def _capture_payload(
    *,
    ok: bool,
    path: str,
    width: int = 0,
    height: int = 0,
    bytes: int = 0,
    error: str = "",
    hint: str = "",
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "path": path,
        "width": int(width),
        "height": int(height),
        "bytes": int(bytes),
        "error": error,
        "hint": hint,
        "elapsed_ms": int(elapsed_ms),
    }


def open_url(url: str) -> dict[str, Any]:
    """用系统默认浏览器打开 URL（仅 http/https；失败返回 ok=False，不抛异常）。"""
    text = str(url or "").strip()
    if not text:
        return _open_payload(False, "", error="url 不能为空", hint="传入完整 http(s) URL，例如 http://127.0.0.1:8000/")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return _open_payload(
            False,
            text,
            error=f"拒绝打开非 http(s) URL：{parsed.scheme or '<空>'}:",
            hint="只允许 http/https（避免 file:/javascript: 等本地/脚本协议）",
        )
    try:
        opened = bool(webbrowser.open(text))
    except Exception as exc:  # noqa: BLE001 - webbrowser 在无桌面环境可能抛错
        return _open_payload(False, text, error=f"{type(exc).__name__}: {exc}", hint="检查默认浏览器/桌面会话")
    if not opened:
        return _open_payload(
            False,
            text,
            error="webbrowser.open 返回 False（未找到可用浏览器）",
            hint="把 URL 手动复制到浏览器，或配置系统默认浏览器后重试",
        )
    return _open_payload(True, text)


def _open_payload(ok: bool, url: str, *, error: str = "", hint: str = "") -> dict[str, Any]:
    return {"ok": bool(ok), "url": url, "opened": bool(ok), "error": error, "hint": hint}


# ---------------------------------------------------------------------------
# 视觉审查
# ---------------------------------------------------------------------------
def ui_review(image_path: str = "", question: str = "", timeout_s: int = 90) -> dict[str, Any]:
    """审查一张截图：走 computer.vision_inspect；VLM 不可用/空答案时明确失败（不伪造）。"""
    started = time.perf_counter()
    target = str(image_path or "").strip()
    capture_result: dict[str, Any] | None = None
    if not target:
        capture_result = capture()
        if not capture_result.get("ok"):
            return _review_payload(
                ok=False,
                error=f"截图失败，无法视觉审查：{capture_result.get('error') or 'capture failed'}",
                hint=str(capture_result.get("hint") or "先 screen_screenshot 取得有效截图路径"),
                elapsed_ms=_elapsed_ms(started),
                image_path="",
                question=str(question or ""),
            )
        target = str(capture_result.get("path") or "")
    review_question = str(question or "").strip() or DEFAULT_REVIEW_QUESTION
    try:
        raw = computer.vision_inspect(
            image_path=target,
            question=review_question,
            timeout_s=float(max(5, min(int(timeout_s), 300))),
        )
    except Exception as exc:  # noqa: BLE001 - 封装层不抛异常
        return _review_payload(
            ok=False,
            error=f"视觉审查调用异常：{type(exc).__name__}: {exc}",
            hint=VLM_UNAVAILABLE_HINT,
            elapsed_ms=_elapsed_ms(started),
            image_path=target,
            question=review_question,
        )
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    answer = str(data.get("answer") or "").strip()
    model = str(data.get("model") or "")
    if not raw.get("ok"):
        error = str(raw.get("error") or data.get("error") or "视觉审查失败")
        hint = str(raw.get("hint") or data.get("hint") or VLM_UNAVAILABLE_HINT)
        code = str(data.get("code") or "")
        if code:
            error = f"{error}（{code}）"
        return _review_payload(
            ok=False,
            error=error,
            hint=hint or VLM_UNAVAILABLE_HINT,
            elapsed_ms=_elapsed_ms(started),
            image_path=target,
            question=review_question,
            model=model,
        )
    if not answer:
        # 端点在线但没返回文本（reasoning-only 模型 / 缺视觉投影）：如实失败，不编造
        return _review_payload(
            ok=False,
            error="VLM 返回空答案（模型未输出 content）",
            hint=VLM_UNAVAILABLE_HINT,
            elapsed_ms=_elapsed_ms(started),
            image_path=target,
            question=review_question,
            model=model,
        )
    findings = extract_findings(answer)
    payload = _review_payload(
        ok=True,
        answer=answer,
        findings=findings,
        model=model,
        elapsed_ms=_elapsed_ms(started) or _to_int(data.get("elapsed_ms")),
        image_path=target,
        question=review_question,
    )
    if capture_result is not None:
        payload["capture"] = capture_result
    return payload


def capture_and_review(
    region: str = "",
    hwnd: int = 0,
    question: str = "",
    timeout_s: int = 90,
    *,
    path: str = "",
) -> dict[str, Any]:
    """先截图再审查（一次拿齐截图信息与视觉结论）。"""
    shot = capture(path, region=region, hwnd=hwnd)
    if not shot.get("ok"):
        return {
            "ok": False,
            "image_path": str(shot.get("path") or ""),
            "answer": "",
            "findings": [],
            "model": "",
            "elapsed_ms": int(shot.get("elapsed_ms") or 0),
            "capture": shot,
            "review": {},
            "error": f"截图失败：{shot.get('error') or 'capture failed'}",
            "hint": str(shot.get("hint") or "先确认桌面会话/窗口可用"),
        }
    review = ui_review(str(shot.get("path") or ""), question, timeout_s)
    return {
        "ok": bool(review.get("ok")),
        "image_path": str(shot.get("path") or ""),
        "answer": str(review.get("answer") or ""),
        "findings": list(review.get("findings") or []),
        "model": str(review.get("model") or ""),
        "elapsed_ms": int(review.get("elapsed_ms") or 0),
        "capture": shot,
        "review": review,
        "error": str(review.get("error") or ""),
        "hint": str(review.get("hint") or ""),
    }


def _review_payload(
    *,
    ok: bool,
    answer: str = "",
    findings: list[dict[str, Any]] | None = None,
    model: str = "",
    elapsed_ms: int = 0,
    image_path: str = "",
    question: str = "",
    error: str = "",
    hint: str = "",
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "answer": str(answer or ""),
        "findings": list(findings or []),
        "model": str(model or ""),
        "elapsed_ms": int(elapsed_ms),
        "image_path": str(image_path or ""),
        "question": str(question or ""),
        "error": str(error or ""),
        "hint": str(hint or ""),
    }


# ---------------------------------------------------------------------------
# findings 抽取（确定性启发式，不依赖模型输出格式）
# ---------------------------------------------------------------------------
def _classify_finding(text: str) -> str:
    lowered = text.lower()
    if any(hint.lower() in lowered for hint in _ISSUE_HINTS):
        return "issue"
    if any(hint.lower() in lowered for hint in _LAYOUT_HINTS):
        return "layout"
    if any(hint.lower() in lowered for hint in _TEXT_HINTS):
        return "text"
    if any(hint.lower() in lowered for hint in _SUGGESTION_HINTS):
        return "suggestion"
    return "observation"


def extract_findings(answer: str, *, limit: int = _MAX_FINDINGS) -> list[dict[str, Any]]:
    """把 VLM 自由文本答案拆成确定性 findings（分句/去 bullet/去重/分类）。"""
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_line in str(answer or "").splitlines():
        line = _BULLET_RE.sub("", raw_line).strip()
        if not line or line.startswith("#") or len(line) < 4:
            continue
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            for clause in _CLAUSE_SPLIT_RE.split(sentence):
                text = _BULLET_RE.sub("", clause).strip(" \t-*•")
                if len(text) < 4 or len(text) > 300:
                    continue
                key = re.sub(r"\s+", "", text).lower()
                if key in seen:
                    continue
                seen.add(key)
                findings.append({"kind": _classify_finding(text), "text": text})
                if len(findings) >= limit:
                    return findings
    return findings


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _to_int(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


__all__ = [
    "DEFAULT_REVIEW_QUESTION",
    "VLM_UNAVAILABLE_HINT",
    "capture",
    "capture_and_review",
    "extract_findings",
    "open_url",
    "ui_review",
]
