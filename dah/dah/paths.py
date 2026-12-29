"""路径与外部工具发现（全部可用环境变量覆盖，保证可移植/可测试）。

本模块 OWNED BY Lead。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _env_path(name: str, default: str) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else Path(default)


REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = _env_path("DAH_DATA_DIR", str(REPO_ROOT / "data"))
PROJECTS_DIR = DATA_DIR / "projects"
TRAJ_DIR = DATA_DIR / "trajectories"
EXP_DB = DATA_DIR / "experience.db"
CTX_DB = DATA_DIR / "context.db"

#: 解释器：默认使用当前 Python（可用 DAH_PYTHON 指向虚拟环境解释器）。
VENV_PYTHON = _env_path("DAH_PYTHON", str(sys.executable))

#: 可选外部 guard sidecar；未配置/不存在时使用内置降级门禁。
GUARD_SIDECAR = _env_path("DAH_GUARD_SIDECAR", str(REPO_ROOT / "sidecar"))

#: 可选 codebank 目录（由外部 sidecar 提供时用；未配置时落在本地 data/codebank）。
CODEBANK_DIR = _env_path("DAH_CODEBANK_DIR", str(DATA_DIR / "codebank"))

#: 本地 MCP sidecar 根目录（slm_tools / guard_server / pc_server 三个 Python 包都在这里）。
SIDECAR_ROOT = _env_path("DAH_SIDECAR_ROOT", str(GUARD_SIDECAR))

#: 本地 sidecar 的 MCP server 规格（DAH 作为 MCP client 拉起，stdio 传输）。
#: 全部可用环境变量覆盖，方便测试与换机器。
MCP_SERVERS: dict[str, dict[str, object]] = {
    "slm": {
        "module": "slm_tools.server",
        "timeout": 120.0,
        "cwd": str(SIDECAR_ROOT),
        "description": "本地 RAG / 联网搜索 / codebank / code graph",
    },
    "guard": {
        "module": "guard_server.server",
        "timeout": 300.0,
        "cwd": str(SIDECAR_ROOT),
        "description": "项目门禁（契约 / 里程碑 / cleanroom / 影响面）",
    },
    "pc": {
        "module": "pc_server.server",
        "timeout": 180.0,
        "cwd": str(SIDECAR_ROOT),
        "description": "本机屏幕 / 窗口 / 键鼠 / 视觉理解",
    },
}

#: DSH 用户目录与桌面 profile 的 patch 文件（安装 DAH MCP server 时改写）。
DSH_HOME = _env_path("DAH_DSH_HOME", str(Path.home() / ".dsh"))
DSH_PROFILE = os.environ.get("DAH_DSH_PROFILE", "desktop").strip() or "desktop"
DSH_PATCH = DSH_HOME / "profiles" / DSH_PROFILE / "cordis.patch.yml"

#: 桥接缓存目录（联网检索结果 / 截图 / 审计日志）。
BRIDGE_DIR = DATA_DIR / "bridge"


def find_python() -> str:
    """返回可用的 Python 解释器路径（优先 DAH_PYTHON，其次当前解释器）。"""
    if VENV_PYTHON.is_file():
        return str(VENV_PYTHON)
    return sys.executable


def guard_available() -> bool:
    return (GUARD_SIDECAR / "guard_server" / "service.py").is_file()


def codebank_available() -> bool:
    return (GUARD_SIDECAR / "slm_tools" / "codebank.py").is_file() and CODEBANK_DIR.is_dir()


def mcp_server_spec(name: str) -> dict[str, object] | None:
    """返回本地 sidecar 的 MCP server 启动规格；未知名字返回 None。"""
    spec = MCP_SERVERS.get(name)
    if spec is None:
        return None
    module = str(spec["module"])
    return {
        "name": name,
        "command": find_python(),
        "args": ["-m", module],
        "cwd": str(spec.get("cwd") or SIDECAR_ROOT),
        "timeout": float(spec.get("timeout", 120.0)),
        "module": module,
        "description": str(spec.get("description", "")),
    }


def mcp_available(name: str) -> bool:
    """sidecar 的模块文件与解释器都存在才可用（不真正启动进程）。"""
    spec = mcp_server_spec(name)
    if spec is None:
        return False
    module_path = SIDECAR_ROOT / (str(spec["module"]).replace(".", "/") + ".py")
    return module_path.is_file() and Path(str(spec["command"])).is_file()


def bridge_dirs() -> list[Path]:
    """桥接缓存目录：web 检索缓存 / 截图 / 审计日志。"""
    return [BRIDGE_DIR, BRIDGE_DIR / "cache", BRIDGE_DIR / "cache" / "web", BRIDGE_DIR / "screenshots"]


def ensure_data_dirs() -> None:
    for directory in (DATA_DIR, PROJECTS_DIR, TRAJ_DIR, *bridge_dirs()):
        directory.mkdir(parents=True, exist_ok=True)


def workspace_for(name: str) -> Path:
    """项目工作区：默认 data/projects/<name>。"""
    safe = "".join(char if (char.isalnum() or char in "._-") else "_" for char in name)
    return PROJECTS_DIR / safe
