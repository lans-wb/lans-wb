"""从自然语言任务里抽出结构化输入（路径 / JSON 片段）。

为什么需要（第 67 轮）
--------------------
MCP 工具组入口 `dah` 最自然的用法是 `{"task": "..."}`（只给自然语言）。审计发现有一类
同样的缺陷：**部分 handler 把整句 task 直接当结构化参数用**。

| action | 输入 | 旧行为 |
|---|---|---|
| `file` | 「帮我读一下 README.md」 | 把整句当路径 → `文件不存在：<repo-root>\\帮我读一下 README.md` |
| `media` | 「看看 data/demo/ui_demo.png 这张图多大」 | 同上 |
| `doc` | 「把这个 Excel 转成 CSV」 | 同上 |
| `data` | 「解析一下这段 JSON：{"a": 1}」 | 「输入里没有 JSON 片段」 |

`calc` 上一轮已经修过同类问题（抽算式）。这里给路径/JSON 提供同样的能力。

设计原则：**只在 `params` 里没有显式给值时兜底**，而且抽不出来就原样返回，让原有报错
行为保持不变（不掩盖真实错误）。
"""

from __future__ import annotations

import json
import re
from typing import Any

#: 路径分隔符与常见后缀（用于从自然语言里定位文件路径）
_PATH_SUFFIXES = (
    ".md", ".txt", ".py", ".json", ".yaml", ".yml", ".toml", ".ini", ".csv",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".log", ".zip", ".gz", ".tgz", ".tar", ".bz2", ".7z", ".rar",
    ".html", ".htm", ".xml", ".sql", ".db", ".sqlite", ".bat", ".sh", ".ps1",
)

#: 路径字符集（允许中文、空格以外的普通路径字符）
_PATH_CHARS = re.compile(r"[A-Za-z0-9_\-./\\:\u4e00-\u9fa5@+%~]")


def extract_path(text: str) -> str:
    """从自然语言里抽出最像文件路径的一段；抽不出来返回空串。

    策略：
    1. 找**以已知后缀结尾**的位置，然后**向前扩展**紧邻的路径字符（含目录/盘符/中文），
       这样 `打开 E:/proj/main.py` 能整段拿到 `E:/proj/main.py` 而不是 `/proj/main.py`；
    2. 多个候选取最长的；
    3. 抽不出来返回空串（调用方沿用原文，保持原有报错）。

    只返回**单个**最具体的候选，不做猜测性拼接。
    """
    raw = str(text or "")
    if not raw.strip():
        return ""
    lowered = raw.lower()
    candidates: list[str] = []
    for suffix in _PATH_SUFFIXES:
        start = 0
        while True:
            position = lowered.find(suffix, start)
            if position == -1:
                break
            start = position + len(suffix)
            # 向后确认后缀已完整（避免 .json 命中 .jsonl 之类）
            after = raw[start:start + 1]
            if after and (after.isalnum() or after in "_-"):
                continue
            # 向前扩展路径字符
            begin = position
            while begin > 0 and _PATH_CHARS.match(raw[begin - 1]):
                begin -= 1
            candidates.append(raw[begin:start])
    if not candidates:
        # 没有已知后缀时，退一步找带分隔符的片段（可能是不带后缀的目录/文件）
        for run in re.findall(r"(?:[A-Za-z]:)?[\w\-./\\\u4e00-\u9fa5@+%~]+", raw):
            if ("/" in run or "\\" in run) and not run.lower().endswith(("http:", "https:")):
                candidates.append(run)
    if not candidates:
        return ""
    # 取最长（最具体）的候选，并去掉首尾标点
    candidates.sort(key=len, reverse=True)
    best = candidates[0].strip("\"'`（）()【】 ")
    # 去掉开头可能粘连的引号/冒号
    best = best.lstrip("：:，,")
    return best


def extract_json_text(text: str) -> str:
    """从自然语言里抽出 JSON 片段（对象或数组）；抽不出来返回空串。

    用**括号配对扫描**而不是正则：能正确跨行、能处理嵌套。
    """
    raw = str(text or "")
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        while start != -1:
            depth = 0
            in_string = False
            escaped = False
            for index in range(start, len(raw)):
                char = raw[index]
                if in_string:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                    continue
                if char == '"':
                    in_string = True
                elif char == opener:
                    depth += 1
                elif char == closer:
                    depth -= 1
                    if depth == 0:
                        candidate = raw[start:index + 1]
                        try:
                            json.loads(candidate)
                        except ValueError:
                            break
                        return candidate
            start = raw.find(opener, start + 1)
    return ""


def path_or_task(params: dict[str, Any], task: str, *keys: str) -> str:
    """取路径型参数：先看 params（按 keys 顺序），再尝试从 task 里抽，最后退回整句。

    特殊处理：**task 明显是自然语言**（含中文/空格/常见动词）且抽不出路径时，返回空串，
    让调用方报「需要 path」而不是「文件不存在：<整句>」。否则用户只看到一句
    「文件不存在：<repo-root>\\把这个 Excel 转成 CSV」——既不知道要什么，也看不出是
    自己没给路径（第 67 轮实测）。
    """
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extracted = extract_path(task)
    if extracted:
        return extracted
    raw = str(task or "").strip()
    if looks_like_natural_language(raw):
        return ""
    return raw


_NL_MARKERS = (
    "帮我", "给我", "把", "这个", "那个", "一下", "看看", "查看", "读", "写", "转",
    "生成", "整理", "分析", "处理", "什么", "多少", "怎么", "能", "要", "的",
)


def looks_like_natural_language(text: str) -> bool:
    """判断一段文本是否像自然语言指令（而不是路径/标识符）。

    判据（任一命中即认为是自然语言）：
    - 含中文虚词/动词（`_NL_MARKERS`）；
    - 含空白且不是"带后缀的路径形态"（路径里通常没有空格）。
    """
    raw = str(text or "").strip()
    if not raw:
        return False
    if any(marker in raw for marker in _NL_MARKERS):
        return True
    if " " in raw or "\t" in raw:
        # 允许「<Program Files>\a.txt」这类带空格路径：有分隔符且以已知后缀结尾
        if ("/" in raw or "\\" in raw) and any(
                raw.lower().endswith(suffix) for suffix in _PATH_SUFFIXES):
            return False
        return True
    return False


def json_text_or_task(params: dict[str, Any], task: str, *keys: str) -> str:
    """取 JSON 文本：先看 params，再从 task 里抽 JSON 片段，最后退回整句。"""
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value
    extracted = extract_json_text(task)
    if extracted:
        return extracted
    return str(task or "")
