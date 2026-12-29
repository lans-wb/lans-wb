"""大项目能力包的内部文件/哈希辅助（非公开 API，供 state/impact/scale/stress/refactor 复用）。

约定：
- 所有路径统一为相对 workspace 的 posix 风格（``pkg/mod/models.py``）；
- 哈希统一 sha256 前 16 位十六进制，便于写进 JSON/日志；
- 只读扫描，不写文件（写盘由各模块用 ``dah.util.write_text`` 原子完成）。
"""

from __future__ import annotations

import hashlib
import json
import posixpath
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..util import stable_hash

#: 扫描项目代码时忽略的目录（构建产物/缓存/依赖/门禁元数据）。
IGNORED_PARTS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".dah",
        ".guard",
        "data",
    }
)
#: 代码文件后缀（影响面/重构只关心确定可解析的源码与脚本）。
CODE_SUFFIXES: tuple[str, ...] = (".py",)
#: 入口文件候选名。
ENTRY_NAMES: frozenset[str] = frozenset({"main.py", "app.py", "__main__.py", "cli.py"})


def normalize_rel(path: str | Path) -> str:
    """统一为相对 posix 路径（去掉 ``./``；拒绝绝对路径/越界）。"""

    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ".." in text.split("/"):
        return ""
    return posixpath.normpath(text) if text else ""


def rel_to(path: str | Path, root: str | Path) -> str:
    """把绝对/相对路径转成相对 root 的 posix 路径；不在 root 下返回空串。"""

    target = Path(path)
    try:
        return target.resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return ""


def iter_workspace_files(
    workspace: str | Path,
    *,
    suffixes: Iterable[str] = CODE_SUFFIXES,
    include_data: bool = False,
) -> list[str]:
    """扫描 workspace 下的文件（相对 posix 路径，稳定排序）。"""

    root = Path(workspace)
    if not root.is_dir():
        return []
    suffix_set = tuple(suffix.lower() for suffix in suffixes)
    results: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = rel_to(path, root)
        if not relative:
            continue
        parts = relative.split("/")
        ignored = IGNORED_PARTS - ({"data"} if include_data else set())
        if any(part in ignored for part in parts):
            continue
        if suffix_set and not relative.lower().endswith(suffix_set):
            continue
        results.append(relative)
    return sorted(results)


def iter_python_files(workspace: str | Path) -> list[str]:
    """扫描 workspace 下的 Python 文件（相对 posix 路径，稳定排序）。"""

    return iter_workspace_files(workspace, suffixes=(".py",))


def module_name_for(relative: str) -> str:
    """相对路径 -> 点分模块名（``pkg/mod/models.py`` -> ``pkg.mod.models``）。

    ``__init__.py`` 归到其包名（``pkg/mod/__init__.py`` -> ``pkg.mod``）；
    根目录 ``main.py`` -> ``main``。
    """

    norm = normalize_rel(relative)
    if not norm:
        return ""
    segments = norm.split("/")
    if segments[-1] in ("__init__.py", "__main__.py"):
        segments = segments[:-1]
    else:
        segments[-1] = segments[-1][:-3] if segments[-1].endswith(".py") else segments[-1]
    return ".".join(segment for segment in segments if segment)


def module_of_file(relative: str) -> str:
    """文件所属包的点分名（``pkg/mod/models.py`` -> ``pkg.mod``）。"""

    name = module_name_for(relative)
    norm = normalize_rel(relative)
    if norm.endswith("__init__.py"):
        return name
    return name.rsplit(".", 1)[0] if "." in name else ""


def is_test_path(relative: str) -> bool:
    """判断是否测试文件：``tests/`` 下或文件名 ``test_*.py`` / ``*_test.py``。"""

    norm = normalize_rel(relative)
    if not norm:
        return False
    parts = norm.split("/")
    name = parts[-1]
    return "tests" in parts or name.startswith("test_") or name.endswith("_test.py")


def is_entry_path(relative: str) -> bool:
    """判断是否入口文件候选（main.py/app.py/__main__.py/cli.py 或根目录 cli.py）。"""

    norm = normalize_rel(relative)
    if not norm:
        return False
    name = norm.split("/")[-1]
    return name in ENTRY_NAMES or (name == "cli.py" and "/" not in norm)


def sha256_text(text: str) -> str:
    """文本 sha256（前 16 位），用于 spec/文件漂移检测。"""

    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def sha256_file(path: str | Path) -> str:
    """文件内容 sha256（前 16 位）；不可读返回空串。"""

    try:
        return sha256_text(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""


def stable_project_key(workspace: str | Path) -> str:
    """项目 key：由 workspace 绝对路径稳定哈希得到（同一工作区永远同 key）。"""

    absolute = str(Path(workspace).resolve())
    return f"proj_{stable_hash('dah-bigproject', absolute, length=12)}"


def read_json_safe(path: str | Path, default: Any = None) -> Any:
    """容错读取 JSON（缺失/损坏返回 default）。"""

    target = Path(path)
    if not target.is_file():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def hash_files(workspace: str | Path, files: Iterable[str] | None = None) -> dict[str, str]:
    """对给定相对文件列表（缺省=全部 py）计算内容哈希；缺失文件不进入结果。"""

    root = Path(workspace)
    relatives = list(files) if files is not None else iter_python_files(root)
    hashes: dict[str, str] = {}
    for relative in relatives:
        norm = normalize_rel(relative)
        if not norm:
            continue
        target = root / norm
        if target.is_file():
            hashes[norm] = sha256_file(target)
    return dict(sorted(hashes.items()))


def describe_hashes(hashes: Mapping[str, str]) -> str:
    """给漂移摘要用的短文本。"""

    return f"{len(hashes)} 个文件已记录内容哈希"
