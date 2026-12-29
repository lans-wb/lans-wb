"""DAH Kit 可选依赖探测：核心纯 stdlib，增强能力按"装了就用、没装就诚实降级"。

设计约束（很重要）：

- DAH 被 MCP 拉起的解释器**不一定**是用户装了很多库的那个 venv（本机实测：系统 Python 3.15
  没有 PIL，`<slm2-root>\\.venv` 有 PIL 13）。所以任何"必须装某个库才能用"的能力都不能算核心能力。
- 因此：核心（文件/文本/数据/网络/系统/时间/存储/报告/编排/PNG/JPEG/GIF/BMP 解析、SVG 图表、
  xlsx/docx/pptx 读写、PDF 文本）全部纯 stdlib 实现；PIL 只用来加速图片转码/缩放。
- `probe()` 结果进 `capability` 输出，让模型一眼看到"这台机器上能到什么程度"，而不是猜。
"""

from __future__ import annotations

import importlib
from typing import Any

#: 关心的可选依赖：模块名 → 展示名
OPTIONAL: dict[str, str] = {
    "PIL": "Pillow（图片转码/缩放/EXIF 增强）",
    "yaml": "PyYAML（YAML 完整语法；缺失走内置子集解析）",
    "numpy": "numpy（数值加速；缺失走纯 Python）",
    "openpyxl": "openpyxl（xlsx 读取；缺失走内置 zip+XML 解析）",
    "docx": "python-docx（docx 读取；缺失走内置 zip+XML 解析）",
    "pptx": "python-pptx（pptx 读取；缺失走内置 zip+XML 解析）",
    "matplotlib": "matplotlib（位图图表；缺失走内置 SVG 图表）",
    "lxml": "lxml（XML 加速；缺失走 xml.etree）",
}

#: 关键能力探针：有些"残包"能 import 但没有核心对象（本机实测 PIL 能 import 却缺 Image），
#: 只看 import 会误报"已安装"，导致上层尝试调用后抛 AttributeError —— 这里按能力判定。
REQUIRED_ATTRS: dict[str, str] = {
    "PIL": "Image",
    "yaml": "safe_load",
    "openpyxl": "load_workbook",
    "docx": "Document",
    "pptx": "Presentation",
    "matplotlib": "pyplot",
    "lxml": "etree",
    "numpy": "array",
}

_CACHE: dict[str, str | None] | None = None
_BROKEN: dict[str, str] = {}


def _version_of(module: Any) -> str:
    for attr in ("__version__", "VERSION", "version"):
        value = getattr(module, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, tuple) and value:
            return ".".join(str(part) for part in value)
    return "unknown"


def probe(refresh: bool = False) -> dict[str, str | None]:
    """探测可选依赖：{模块名: 版本或 None}。结果进程内缓存（导入一次很便宜，但别循环调）。

    "装了但缺核心对象"的残包按**未安装**处理（返回 None），并在 `broken()` 里留下说明，
    这样上层永远不会因为 import 成功就去调用不存在的属性。
    """
    global _CACHE, _BROKEN
    if _CACHE is not None and not refresh:
        return dict(_CACHE)
    found: dict[str, str | None] = {}
    broken: dict[str, str] = {}
    for name in OPTIONAL:
        try:
            module = importlib.import_module(name)
        except Exception:  # noqa: BLE001 - 任何导入失败都等同于"没有"
            found[name] = None
            continue
        required = REQUIRED_ATTRS.get(name)
        if required and not hasattr(module, required):
            found[name] = None
            broken[name] = f"{name} 可 import 但缺 {required}（残包），按未安装处理"
            continue
        found[name] = _version_of(module)
    _CACHE = found
    _BROKEN = broken
    return dict(found)


def broken() -> dict[str, str]:
    """返回"能 import 但不可用"的依赖说明（供 capability 输出，避免误报已装）。"""
    probe()
    return dict(_BROKEN)


def has(name: str) -> bool:
    """某个可选依赖是否可用。"""
    return bool(probe().get(name))


def version(name: str) -> str:
    """可选依赖版本（无则空串）。"""
    return probe().get(name) or ""


def load(name: str) -> Any | None:
    """拿到已安装模块对象（没有则 None，不抛）。"""
    if not has(name):
        return None
    try:
        return importlib.import_module(name)
    except Exception:  # noqa: BLE001
        return None


def describe(*, limit: int = 6) -> list[str]:
    """capability 用的紧凑描述：只报"装了哪些增强"，没装的合并成一句。"""
    found = probe()
    installed = [f"{name} {ver}" for name, ver in found.items() if ver]
    missing = [name for name, ver in found.items() if not ver]
    lines: list[str] = []
    if installed:
        lines.append("增强依赖：" + "、".join(installed[:limit]))
    if missing:
        lines.append("未装（走内置纯 stdlib 实现）：" + "、".join(missing[:limit]))
    for note in list(broken().values())[:2]:
        lines.append("注意：" + note)
    return lines


def degrade_note(name: str, fallback: str) -> str:
    """降级提示句（统一口径，避免每个模块自己编）。"""
    return f"未装 {name}，已用{fallback}"
