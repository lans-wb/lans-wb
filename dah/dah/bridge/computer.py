"""计算机能力封装（pc sidecar）+ 安全策略 + 审计日志。

安全策略（硬要求，先于调用执行）：
1. 危险组合键默认**拒绝**（win+r / win+x / win+l / win+e / ctrl+shift+esc / ctrl+alt+del / alt+f4 等）；
   只有显式 `allow_dangerous=True` 才转发给 sidecar（协议仍要求先聚焦目标窗口）；
2. 键盘输入（type/key）前必须 `window_focus(...)` 且 `verified=True`；
   可传 `expect_hwnd` 额外校验前台窗口没有被切换（防止把输入打到未知窗口）；
3. 所有动作（含被拒绝的动作）追加审计日志 `data/bridge/pc-audit.jsonl`（JSONL，UTF-8）；
   审计不记录完整输入文本，只记录长度与 sha256 前缀（隐私）；
4. 截图真实落盘 `data/bridge/screenshots/`，返回实际路径；
5. 失败统一返回 ok=False + error + hint，不抛异常；sidecar 不可用明确 unavailable。

公开 API：
    pc_status() / screen_info() / window_list() / window_focus(...)
    screenshot(...)（别名 screen_screenshot）/ keyboard_type(...) / keyboard_key(...)
    mouse_click(...) / vision_inspect(...) / focus_state() / reset_focus()
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

from .. import paths, util
from .client import UNAVAILABLE_HINT, mcp_call
from .servers import PC_TOOL_HINTS

SERVER = "pc"

#: 危险组合键（规范化后的按键集合，完全匹配即拒绝）
DANGEROUS_COMBOS: tuple[frozenset[str], ...] = (
    frozenset({"win", "r"}),
    frozenset({"win", "x"}),
    frozenset({"win", "l"}),
    frozenset({"win", "e"}),
    frozenset({"win", "d"}),
    frozenset({"ctrl", "shift", "esc"}),
    frozenset({"ctrl", "alt", "del"}),
    frozenset({"alt", "f4"}),
)
#: 按键别名（统一成 sidecar 认识的名字）
_KEY_ALIASES = {
    "windows": "win",
    "super": "win",
    "meta": "win",
    "escape": "esc",
    "return": "enter",
    "delete": "del",
    "control": "ctrl",
    "option": "alt",
}

_AUDIT_LOCK = threading.Lock()


def _focus_path() -> Any:
    """当前焦点状态（模块级，供 keyboard_* 校验；测试可 reset_focus）。"""
    global _FOCUS
    return _FOCUS


_FOCUS: dict[str, Any] = {"verified": False, "hwnd": 0, "title": "", "ts": ""}


# ---------------------------------------------------------------------------
# 基础调用 / 审计
# ---------------------------------------------------------------------------
def _audit_path() -> Any:
    """审计日志路径（可用 monkeypatch 覆盖到临时目录）。"""
    directory = paths.BRIDGE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "pc-audit.jsonl"


def _screenshots_dir() -> Any:
    """截图目录（可用 monkeypatch 覆盖到临时目录）。"""
    directory = paths.BRIDGE_DIR / "screenshots"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _redact_arguments(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """审计用的参数摘要：不记录完整键盘文本（只记长度/哈希）。"""
    redacted: dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        if key in ("text", "keys") and isinstance(value, str):
            redacted[key] = {
                "chars": len(value),
                "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest()[:16],
            }
        elif isinstance(value, (str, int, float, bool)) or value is None:
            redacted[key] = value
        elif isinstance(value, (list, tuple)):
            redacted[key] = [str(item)[:80] for item in value[:10]]
        else:
            redacted[key] = str(value)[:120]
    return redacted


def _audit(action: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
    """追加一条审计记录（失败静默：审计不是正确性依赖，但不能抛异常）。"""
    record = {
        "ts": util.now_iso(),
        "action": str(action),
        "server": SERVER,
        "ok": bool(result.get("ok")),
        "error": str(result.get("error") or "")[:300],
        "arguments": _redact_arguments(action, arguments),
        "focus": dict(_FOCUS),
        "data_summary": _summarize_data(action, result.get("data") or {}),
    }
    try:
        with _AUDIT_LOCK:
            with _audit_path().open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except (OSError, ValueError, TypeError):
        return


def _summarize_data(action: str, data: Any) -> dict[str, Any]:
    """审计里的结果摘要（只留关键字段，避免日志膨胀）。"""
    if not isinstance(data, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in ("path", "saved_path", "width", "height", "count", "verified", "hwnd", "title", "ok"):
        if key in data:
            value = data[key]
            summary[key] = value if isinstance(value, (int, float, bool)) else str(value)[:200]
    if isinstance(data.get("windows"), list):
        summary["windows"] = len(data["windows"])
    return summary


def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """调用 pc 工具并归一化（不抛异常）。"""
    try:
        raw = mcp_call(SERVER, tool, **arguments)
    except Exception as exc:  # noqa: BLE001 - 封装层不抛异常
        return {
            "ok": False,
            "server": SERVER,
            "tool": tool,
            "text": "",
            "data": {},
            "error": f"{type(exc).__name__}: {exc}",
            "hint": PC_TOOL_HINTS.get(tool, "检查 pc sidecar 与桌面会话"),
            "elapsed_ms": 0,
            "unavailable": False,
        }
    if not isinstance(raw, dict):
        raw = {"ok": False, "error": f"非预期返回类型: {type(raw).__name__}"}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    ok = bool(raw.get("ok"))
    error = str(raw.get("error") or "")
    unavailable = bool(raw.get("unavailable")) or error.startswith("unavailable")
    hint = str(raw.get("hint") or "")
    if ok and isinstance(data, dict) and data.get("ok") is False:
        ok = False
        error = str(data.get("error") or data.get("hint") or "工具内部失败")
        hint = hint or str(data.get("hint") or PC_TOOL_HINTS.get(tool, ""))
    if not ok and not hint:
        hint = UNAVAILABLE_HINT if unavailable else PC_TOOL_HINTS.get(tool, "检查 server_status 后重试")
    return {
        "ok": ok,
        "server": SERVER,
        "tool": tool,
        "text": str(raw.get("text") or ""),
        "data": data,
        "error": error,
        "hint": hint,
        "elapsed_ms": int(raw.get("duration_ms") or 0),
        "unavailable": unavailable,
    }


def _reject(tool: str, error: str, *, hint: str, code: str) -> dict[str, Any]:
    """构造安全拒绝结果（不调用 sidecar，但写审计）。"""
    return {
        "ok": False,
        "server": SERVER,
        "tool": tool,
        "text": "",
        "data": {"code": code},
        "error": error,
        "hint": hint,
        "elapsed_ms": 0,
        "unavailable": False,
        "rejected": True,
    }


# ---------------------------------------------------------------------------
# 屏幕 / 窗口
# ---------------------------------------------------------------------------
def pc_status() -> dict[str, Any]:
    """状态快照：屏幕/光标/前台窗口/审计/截图目录/视觉端点/安全配置。"""
    result = _call("pc_status", {})
    _audit("pc_status", {}, result)
    return result


def screen_info() -> dict[str, Any]:
    """屏幕信息：分辨率/虚拟屏/多屏/DPI/光标位置。"""
    result = _call("screen_info", {})
    _audit("screen_info", {}, result)
    return result


def window_list() -> dict[str, Any]:
    """枚举可见顶层窗口；返回 windows/count。"""
    result = _call("window_list", {})
    windows = result["data"].get("windows")
    if not isinstance(windows, list):
        windows = []
    result["windows"] = windows
    result["count"] = len(windows)
    _audit("window_list", {}, result)
    return result


def window_focus(title: str = "", pid: int = 0, hwnd: int = 0) -> dict[str, Any]:
    """聚焦窗口（title/pid/hwnd 三选一）；verified=True 后键盘封装才允许输入。"""
    arguments: dict[str, Any] = {}
    if title:
        arguments["title"] = str(title)
    if pid:
        arguments["pid"] = int(pid)
    if hwnd:
        arguments["hwnd"] = int(hwnd)
    result = _call("window_focus", arguments)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    verified = bool(data.get("verified"))
    if result.get("ok") and verified:
        _FOCUS.update(
            {
                "verified": True,
                "hwnd": int(data.get("hwnd") or arguments.get("hwnd") or 0),
                "title": str(data.get("title") or arguments.get("title") or ""),
                "ts": util.now_iso(),
            }
        )
    else:
        _FOCUS.update({"verified": False, "hwnd": 0, "title": "", "ts": util.now_iso()})
    result["verified"] = bool(_FOCUS["verified"])
    result["hwnd"] = int(_FOCUS["hwnd"])
    _audit("window_focus", arguments, result)
    return result


def screenshot(path: str = "", *, region: str = "", hwnd: int = 0) -> dict[str, Any]:
    """截屏并保存到 data/bridge/screenshots/（全屏或 region/hwnd 窗口）。"""
    target = str(path or "").strip()
    if not target:
        stamp = util.now_iso().replace(":", "").replace("-", "").replace("T", "_")
        token = util.stable_hash(region, hwnd, stamp, length=8)
        target = str(_screenshots_dir() / f"shot_{stamp}_{token}.png")
    else:
        target_path = paths.BRIDGE_DIR / "screenshots" / target
        target = str(target_path if not target_path.is_absolute() else target_path)
    arguments: dict[str, Any] = {"path": target}
    if region:
        arguments["region"] = str(region)
    if hwnd:
        arguments["hwnd"] = int(hwnd)
    result = _call("screen_screenshot", arguments)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    saved = str(data.get("path") or data.get("saved_path") or target)
    result["path"] = saved
    result["saved_path"] = saved
    _audit("screenshot", arguments, result)
    return result


#: 与 sidecar 工具名对齐的别名（CLI/注册时可直接用）
screen_screenshot = screenshot


# ---------------------------------------------------------------------------
# 键盘（先聚焦校验）
# ---------------------------------------------------------------------------
def _focus_gate(tool: str, *, expect_hwnd: int = 0) -> dict[str, Any] | None:
    """键盘前置校验：必须 window_focus verified=True；返回拒绝结果或 None。"""
    focus = _focus_path()
    if not focus.get("verified"):
        rejected = _reject(
            tool,
            "拒绝键盘输入：尚未聚焦目标窗口（需要 window_focus 返回 verified=True）",
            hint="先调用 window_focus(title/hwnd) 并用返回值 verified=True 确认聚焦，再键盘输入",
            code="FOCUS_NOT_VERIFIED",
        )
        _audit(tool, {"expect_hwnd": expect_hwnd}, rejected)
        return rejected
    expected = int(expect_hwnd or 0)
    current = int(focus.get("hwnd") or 0)
    if expected and current and expected != current:
        rejected = _reject(
            tool,
            f"拒绝键盘输入：前台窗口已变化（已聚焦 hwnd={current}，期望 {expected}）",
            hint="重新 window_focus 目标窗口后再输入，或更新 expect_hwnd",
            code="FOCUS_MISMATCH",
        )
        _audit(tool, {"expect_hwnd": expected}, rejected)
        return rejected
    return None


def keyboard_type(
    text: str,
    *,
    interval_ms: int = 10,
    method: str = "sendinput",
    expect_hwnd: int = 0,
) -> dict[str, Any]:
    """向已聚焦窗口输入文本（安全：必须先 window_focus verified=True）。"""
    blocked = _focus_gate("keyboard_type", expect_hwnd=expect_hwnd)
    if blocked is not None:
        return blocked
    arguments: dict[str, Any] = {
        "text": str(text or ""),
        "interval_ms": max(0, int(interval_ms)),
        "method": str(method or "sendinput"),
    }
    if expect_hwnd:
        arguments["expect_hwnd"] = int(expect_hwnd)
    elif _FOCUS.get("hwnd"):
        arguments["expect_hwnd"] = int(_FOCUS["hwnd"])
    result = _call("keyboard_type", arguments)
    _audit("keyboard_type", arguments, result)
    return result


def normalize_keys(keys: str) -> frozenset[str]:
    """把 "Ctrl+Shift+Esc" / "win+r" 规范化成按键集合（小写、去别名）。"""
    text = str(keys or "").lower().replace(" ", "")
    parts = [part for part in text.replace("-", "+").split("+") if part]
    normalized = {_KEY_ALIASES.get(part, part) for part in parts}
    return frozenset(normalized)


def is_dangerous_keys(keys: str) -> bool:
    """判断按键组合是否命中危险组合黑名单（完全匹配）。"""
    return normalize_keys(keys) in DANGEROUS_COMBOS


def keyboard_key(
    keys: str,
    *,
    presses: int = 1,
    allow_dangerous: bool = False,
    expect_hwnd: int = 0,
) -> dict[str, Any]:
    """按组合键（危险组合默认拒绝；仍需先 window_focus verified=True）。"""
    blocked = _focus_gate("keyboard_key", expect_hwnd=expect_hwnd)
    if blocked is not None:
        return blocked
    if is_dangerous_keys(keys) and not allow_dangerous:
        rejected = _reject(
            "keyboard_key",
            f"拒绝危险组合键：{keys}（可能在系统级生效）",
            hint="危险组合默认拒绝；确有需要请显式 allow_dangerous=True 并确认只影响自己的窗口",
            code="DANGEROUS_KEY_REJECTED",
        )
        _audit("keyboard_key", {"keys": str(keys), "presses": presses, "allow_dangerous": allow_dangerous}, rejected)
        return rejected
    arguments: dict[str, Any] = {
        "keys": str(keys or ""),
        "presses": max(1, int(presses)),
        "allow_dangerous": bool(allow_dangerous),
    }
    if expect_hwnd:
        arguments["expect_hwnd"] = int(expect_hwnd)
    elif _FOCUS.get("hwnd"):
        arguments["expect_hwnd"] = int(_FOCUS["hwnd"])
    result = _call("keyboard_key", arguments)
    _audit("keyboard_key", arguments, result)
    return result


# ---------------------------------------------------------------------------
# 鼠标 / 视觉
# ---------------------------------------------------------------------------
def mouse_click(
    x: int | None = None,
    y: int | None = None,
    *,
    button: str = "left",
    double: bool = False,
) -> dict[str, Any]:
    """点击鼠标（可给坐标；未知窗口不要盲点）。"""
    arguments: dict[str, Any] = {"button": str(button or "left"), "double": bool(double)}
    if x is not None:
        arguments["x"] = int(x)
    if y is not None:
        arguments["y"] = int(y)
    result = _call("mouse_click", arguments)
    _audit("mouse_click", arguments, result)
    return result


def mouse_move(x: int, y: int) -> dict[str, Any]:
    """移动鼠标到屏幕坐标（越界会被 sidecar 拒绝）。"""
    arguments = {"x": int(x), "y": int(y)}
    result = _call("mouse_move", arguments)
    _audit("mouse_move", arguments, result)
    return result


def vision_inspect(image_path: str = "", question: str = "", *, timeout_s: float = 0.0) -> dict[str, Any]:
    """用本地视觉模型理解截图（可传 image_path 或自动用最新截图）。"""
    arguments: dict[str, Any] = {}
    if image_path:
        arguments["image_path"] = str(image_path)
    if question:
        arguments["question"] = str(question)
    if timeout_s:
        arguments["timeout_s"] = float(timeout_s)
    result = _call("vision_inspect", arguments)
    _audit("vision_inspect", arguments, result)
    return result


# ---------------------------------------------------------------------------
# 焦点状态（测试/调试）
# ---------------------------------------------------------------------------
def focus_state() -> dict[str, Any]:
    """返回当前聚焦状态（verified/hwnd/title/ts）。"""
    return dict(_focus_path())


def reset_focus() -> None:
    """清除聚焦状态（测试/安全兜底：任何时候都可让键盘输入失效）。"""
    _FOCUS.update({"verified": False, "hwnd": 0, "title": "", "ts": util.now_iso()})


def audit_log_path() -> str:
    """审计日志路径（报告/排查用）。"""
    return str(_audit_path())


__all__ = [
    "DANGEROUS_COMBOS",
    "audit_log_path",
    "focus_state",
    "is_dangerous_keys",
    "keyboard_key",
    "keyboard_type",
    "mouse_click",
    "mouse_move",
    "normalize_keys",
    "pc_status",
    "reset_focus",
    "screen_info",
    "screen_screenshot",
    "screenshot",
    "vision_inspect",
    "window_focus",
    "window_list",
]
