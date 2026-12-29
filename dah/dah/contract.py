"""契约层：包装用户已有 guard sidecar 的确定性契约提取器（OWNED BY Lead）。

为什么复用：<slm2-root>\\sidecar\\guard_server\\contract.py 已实现「需求文本 → 文件/接口符号/
CLI/依赖/质量要求 + sha256」的纯确定性提取（AST + 正则），是经过 50 个测试验证的资产；
本系统不重复造轮子，只做适配与降级。

接口：
    extract_contract(goal_text, spec_text="", *, project_id="dah") -> dict
        # 返回 ArchitectureContract.model_dump() 兼容 dict：files/symbols/cli/dependencies/
        # tech_stack/quality_rules/contract_hash/warnings
    summarize(contract) -> dict
    expected_files(contract) -> list[str]
    expected_symbols(contract) -> list[dict]
    check_symbols(workspace_root, contract) -> list[str]   # 用 AST 校验公开符号是否真实存在
    available() -> bool
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

from . import paths


def available() -> bool:
    return paths.guard_available()


def _guard_contract_module():
    sidecar = str(paths.GUARD_SIDECAR)
    if sidecar not in sys.path:
        sys.path.insert(0, sidecar)
    from guard_server import contract as guard_contract  # type: ignore

    return guard_contract


def extract_contract(goal_text: str, spec_text: str = "", *, project_id: str = "dah") -> dict:
    """确定性提取契约。guard 不可用时返回最小降级契约（文件列表用简单启发式）。"""
    if available():
        module = _guard_contract_module()
        extracted = module.extract_contract(
            project_id=project_id, goal_text=goal_text, spec_text=spec_text, source="spec" if spec_text else "goal"
        )
        payload = extracted.model_dump()
        payload["contract_hash"] = extracted.compute_hash()
        return payload
    return _fallback_extract(goal_text, spec_text)


def _fallback_extract(goal_text: str, spec_text: str) -> dict:
    """guard 缺失时的最小可用降级：从代码块/反引号里抽文件路径。"""
    import re

    text = f"{goal_text}\n{spec_text}"
    files: list[str] = []
    for match in re.finditer(r"`([\w./\\-]+\.(?:py|md|txt|json|bat|toml|cfg|ini))`", text):
        files.append(match.group(1).replace("\\", "/"))
    for match in re.finditer(r"^\s*([\w./\\-]+\.(?:py|md|txt|json|bat|toml|cfg|ini))\s*$", text, re.M):
        files.append(match.group(1).replace("\\", "/"))
    files = list(dict.fromkeys(item for item in files if not item.startswith("..")))
    return {
        "project_id": "dah",
        "version": 1,
        "frozen": True,
        "source": "spec",
        "tech_stack": ["python"],
        "dependencies": [],
        "files": [{"path": item, "role": "", "required": True} for item in files],
        "symbols": [],
        "cli": [],
        "quality_rules": [],
        "contract_hash": "",
        "warnings": ["guard sidecar 不可用：契约提取已降级（仅文件列表）"],
    }


def summarize(contract: dict[str, Any] | None) -> dict[str, Any]:
    if not contract:
        return {"available": False}
    files = contract.get("files") or []
    symbols = contract.get("symbols") or []
    return {
        "available": True,
        "project_id": contract.get("project_id", ""),
        "version": contract.get("version", 0),
        "contract_hash": contract.get("contract_hash", ""),
        "files_total": len(files),
        "files": [item.get("path", "") for item in files if isinstance(item, dict)],
        "symbols_total": len(symbols),
        "symbols": [item.get("name", "") for item in symbols if isinstance(item, dict)],
        "cli": list(contract.get("cli") or []),
        "dependencies": list(contract.get("dependencies") or []),
        "tech_stack": list(contract.get("tech_stack") or []),
        "warnings": list(contract.get("warnings") or []),
    }


def expected_files(contract: dict[str, Any] | None) -> list[str]:
    files = (contract or {}).get("files") or []
    return [item["path"] for item in files if isinstance(item, dict) and item.get("path")]


def expected_symbols(contract: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [item for item in ((contract or {}).get("symbols") or []) if isinstance(item, dict)]


def check_symbols(workspace_root: str | Path, contract: dict[str, Any] | None) -> list[str]:
    """AST 校验契约公开符号是否真实存在（返回缺失列表；空=通过）。"""
    root = Path(workspace_root)
    missing: list[str] = []
    for symbol in expected_symbols(contract):
        name = symbol.get("name") or ""
        rel_file = symbol.get("file") or ""
        kind = symbol.get("kind") or "function"
        if not name:
            continue
        candidate_files = [root / rel_file] if rel_file else []
        if not candidate_files:
            candidate_files = [path for path in root.rglob("*.py") if ".venv" not in str(path)]
        found = False
        for path in candidate_files:
            if not path.is_file():
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError):
                continue
            for node in ast.walk(tree):
                if kind == "class" and isinstance(node, ast.ClassDef) and node.name == name:
                    found = True
                elif kind == "function" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    found = True
                elif kind == "constant" and isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == name:
                            found = True
            if found:
                break
        if not found:
            location = f"{rel_file}:{name}" if rel_file else name
            missing.append(location)
    return missing
