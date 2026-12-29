"""把 DAH MCP server 幂等安装进 DSH profile（OWNED BY teammate: mcp-server）。

背景：DSH 通过 `@deepseek-ai/dsh-mcp-client` 插件拉起本地 stdio MCP server。本脚本把
一份 `mcp-dah` 条目写进 DSH 的 `cordis.patch.yml`（默认 `~/.dsh/profiles/desktop/`），
位置在已有的 `- insert:` 块内、`mcp-slm-tools` 之前，缩进对齐，并用标记注释包起来：

    # >>> dah-mcp
    - id: mcp-dah
      name: '@deepseek-ai/dsh-mcp-client'
      config: ...
    # <<< dah-mcp

用法：
    python scripts/install_mcp.py --check --home <user-home>\\.dsh --profile desktop
    python scripts/install_mcp.py --install                # 安装（幂等：重复执行不重复插入；默认 group）
    python scripts/install_mcp.py --install --mode group    # 工具组模式：2 个工具、单块结果、省 token（默认）
    python scripts/install_mcp.py --install --mode full     # 完整模式：23 个工具（回滚/兼容用）
    python scripts/install_mcp.py --install --dry-run      # 只预览，不落盘
    python scripts/install_mcp.py --remove                 # 删除标记段（同样幂等）
    python scripts/install_mcp.py --check --json           # JSON 输出（CI/自动化用）

保证：纯标准库（YAML 只做文本级插入，不整体重排）；UTF-8 无 BOM；改前自动备份
（`cordis.patch.yml.bak-dah-<时间戳>`）；所有输出为中文；退出码 0=成功/已就绪，1=失败/未就绪。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:  # 允许 `python scripts/install_mcp.py` 直接运行
    sys.path.insert(0, str(_REPO_ROOT))

from dah import paths  # noqa: E402

#: 标记注释（删除本段即可回滚）
BEGIN_MARKER = "# >>> dah-mcp"
END_MARKER = "# <<< dah-mcp"

ENTRY_ID = "mcp-dah"
SERVER_NAME = "dah"
PLUGIN_NAME = "@deepseek-ai/dsh-mcp-client"
#: 两种安装模式：group=极省 token 的工具组（2 工具/单块结果，默认）；full=完整 23 工具
SERVER_MODULES: dict[str, str] = {"group": "dah.toolgroup", "full": "dah.mcp_server"}
DEFAULT_MODE = "group"
#: 兼容旧引用（默认模式对应的模块）
SERVER_MODULE = SERVER_MODULES[DEFAULT_MODE]
MODULE_TO_MODE = {module: mode for mode, module in SERVER_MODULES.items()}
TOOL_CALL_TIMEOUT_MS = 600000

#: `- insert:` 块内列表项缩进（与现有 mcp-slm-tools 对齐）
ITEM_INDENT = "    "
KEY_INDENT = "      "
CONFIG_INDENT = "        "

RESTART_HINT = "重启 DSH 后生效（关闭再打开 DSH，或重启 dsh web 进程）。"

_ENTRY_RE = re.compile(r"^\s*-\s+id:\s*" + re.escape(ENTRY_ID) + r"\s*$")
_INSERT_RE = re.compile(r"^- insert:\s*$")


class InstallError(RuntimeError):
    """安装/检查失败（带可读原因；main 转成退出码 1）。"""


# ---------------------------------------------------------------------------
# 文本 / YAML 片段辅助
# ---------------------------------------------------------------------------
def _yaml_scalar(value: str) -> str:
    """生成 YAML 标量：含特殊字符时用单引号（内部单引号双写）。"""
    text = str(value)
    if not text:
        return "''"
    if re.fullmatch(r"[A-Za-z0-9_.:/\\-]+", text):
        return text
    return "'" + text.replace("'", "''") + "'"


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        inner = text[1:-1]
        return inner.replace("''", "'") if text[0] == "'" else inner.replace('\\"', '"')
    return text


def _read_patch(path: Path) -> tuple[list[str], str, bool]:
    """读取配置为「行列表 + 行尾风格 + 是否以换行结尾」（容忍 BOM 输入）。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InstallError(f"读取 DSH 配置失败: {path}（{exc}）") from exc
    text = raw.decode("utf-8-sig", errors="replace")
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing = text.endswith(("\n", "\r"))
    return text.splitlines(), newline, trailing


def _write_patch(path: Path, lines: list[str], newline: str, trailing: bool = True) -> None:
    """原子写回（UTF-8 无 BOM、不经文本模式换行翻译，保证行尾/尾换行原样保留）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (newline.join(lines) + (newline if trailing and lines else "")).encode("utf-8")
    temp = path.with_name(f"{path.name}.dah-tmp")
    try:
        temp.write_bytes(content)
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def build_block(python: str, cwd: str, mode: str = DEFAULT_MODE) -> list[str]:
    """生成要插入的标记段（行列表，缩进对齐 `- insert:` 块内列表项）。"""
    module = SERVER_MODULES[mode]
    return [
        f"{ITEM_INDENT}{BEGIN_MARKER}（由 scripts/install_mcp.py 管理；删除本标记段即可回滚）",
        f"{ITEM_INDENT}- id: {ENTRY_ID}",
        f"{KEY_INDENT}name: '{PLUGIN_NAME}'",
        f"{KEY_INDENT}config:",
        f"{CONFIG_INDENT}serverName: {SERVER_NAME}",
        f"{CONFIG_INDENT}transport: stdio",
        f"{CONFIG_INDENT}command: {_yaml_scalar(str(python))}",
        f"{CONFIG_INDENT}args:",
        f"{CONFIG_INDENT}  - -m",
        f"{CONFIG_INDENT}  - {module}",
        f"{CONFIG_INDENT}cwd: {_yaml_scalar(str(cwd))}",
        f"{CONFIG_INDENT}toolCallTimeoutMs: {TOOL_CALL_TIMEOUT_MS}",
        f"{ITEM_INDENT}{END_MARKER}",
    ]


# ---------------------------------------------------------------------------
# 结构定位
# ---------------------------------------------------------------------------
def find_marker_block(lines: list[str]) -> tuple[int, int] | None:
    """返回标记段的行区间 [begin, end]（含两端标记行）；没有标记返回 None。"""
    begin = next((index for index, line in enumerate(lines) if BEGIN_MARKER in line), None)
    end = next((index for index, line in enumerate(lines) if END_MARKER in line), None)
    if begin is None and end is None:
        return None
    if begin is None or end is None or end <= begin:
        raise InstallError(f"标记不成对（{BEGIN_MARKER} / {END_MARKER}），请手动检查配置")
    return begin, end


def find_insert_block(lines: list[str]) -> tuple[int, int] | None:
    """返回顶层 `- insert:` 块的行区间 [start, end)（end 为下一个顶层行）。"""
    start = next((index for index, line in enumerate(lines) if _INSERT_RE.match(line)), None)
    if start is None:
        return None
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.startswith((" ", "\t")):
            break
        end += 1
    return start, end


def _insert_anchor(lines: list[str], block: tuple[int, int] | None) -> int:
    """插入位置：insert 块内 `mcp-slm-tools` 之前；找不到就放到块尾/文件尾。"""
    if block is not None:
        start, end = block
        for index in range(start + 1, end):
            if lines[index].strip().startswith("- id: mcp-slm-tools"):
                return index
        return end
    return len(lines)


def _has_unmarked_entry(lines: list[str]) -> bool:
    return any(_ENTRY_RE.match(line) for line in lines)


def _strip_block(lines: list[str]) -> list[str]:
    """去掉已有标记段（不存在时原样返回）。"""
    block = find_marker_block(lines)
    if block is None:
        return lines
    begin, end = block
    return lines[:begin] + lines[end + 1:]


def plan_install(
    lines: list[str], *, python: str, cwd: str, mode: str = DEFAULT_MODE
) -> tuple[list[str], str]:
    """计算安装后的行列表与动作（installed/updated/already）。"""
    if mode not in SERVER_MODULES:
        raise InstallError(f"未知安装模式: {mode}（可选: {', '.join(sorted(SERVER_MODULES))}）")
    block = find_marker_block(lines)
    if block is None and _has_unmarked_entry(lines):
        raise InstallError(
            f"检测到未带标记的 `- id: {ENTRY_ID}` 条目（可能是手工添加）。"
            "为避免重复，请先手动删除该条目再执行 --install"
        )
    new_block = build_block(python, cwd, mode)
    stripped = _strip_block(lines)
    block_after = find_insert_block(stripped)
    anchor = _insert_anchor(stripped, block_after)
    candidate = [*stripped[:anchor], *new_block, *stripped[anchor:]]

    if candidate == lines:
        return candidate, "already"
    return candidate, ("updated" if block is not None else "installed")


def plan_remove(lines: list[str]) -> tuple[list[str], str]:
    """计算卸载后的行列表与动作（removed/absent）。"""
    block = find_marker_block(lines)
    if block is None:
        if _has_unmarked_entry(lines):
            raise InstallError(
                f"检测到未带标记的 `- id: {ENTRY_ID}` 条目，无法安全自动删除；请手动处理"
            )
        return lines, "absent"
    begin, end = block
    return lines[:begin] + lines[end + 1:], "removed"


# ---------------------------------------------------------------------------
# 备份
# ---------------------------------------------------------------------------
def _backup_path(patch: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = patch.with_name(f"{patch.name}.bak-dah-{stamp}")
    suffix = 1
    while candidate.exists():
        candidate = patch.with_name(f"{patch.name}.bak-dah-{stamp}-{suffix}")
        suffix += 1
    return candidate


def _backup(patch: Path) -> str:
    target = _backup_path(patch)
    try:
        shutil.copy2(patch, target)
    except OSError as exc:
        raise InstallError(f"备份失败: {target}（{exc}）") from exc
    return str(target)


# ---------------------------------------------------------------------------
# 三个动作
# ---------------------------------------------------------------------------
def _resolve_patch(home: str | Path, profile: str) -> Path:
    return Path(home).expanduser() / "profiles" / str(profile) / "cordis.patch.yml"


def install(
    home: str | Path,
    profile: str,
    *,
    python: str | None = None,
    cwd: str | None = None,
    mode: str = DEFAULT_MODE,
    dry_run: bool = False,
) -> dict:
    """安装（幂等）：返回结果 dict；不改动时不会产生备份。"""
    if mode not in SERVER_MODULES:
        raise InstallError(f"未知安装模式: {mode}（可选: {', '.join(sorted(SERVER_MODULES))}）")
    patch = _resolve_patch(home, profile)
    if not patch.is_file():
        raise InstallError(f"找不到 DSH 配置: {patch}（请确认 DSH 已安装，或用 --home/--profile 指定）")
    python_path = str(python or paths.find_python())
    cwd_path = str(cwd or _REPO_ROOT)
    lines, newline, trailing = _read_patch(patch)
    candidate, action = plan_install(lines, python=python_path, cwd=cwd_path, mode=mode)
    changed = candidate != lines
    result: dict = {
        "action": action,
        "changed": changed,
        "dry_run": bool(dry_run),
        "patch": str(patch),
        "mode": mode,
        "module": SERVER_MODULES[mode],
        "python": python_path,
        "cwd": cwd_path,
        "backup": "",
        "restart_hint": RESTART_HINT,
    }
    if not changed:
        return result
    if dry_run:
        result["content_preview"] = "\n".join(build_block(python_path, cwd_path, mode))
        return result
    result["backup"] = _backup(patch)
    _write_patch(patch, candidate, newline, trailing)
    return result


def remove(home: str | Path, profile: str, *, dry_run: bool = False) -> dict:
    """卸载（幂等）：删除标记段；无标记时返回 absent。"""
    patch = _resolve_patch(home, profile)
    if not patch.is_file():
        raise InstallError(f"找不到 DSH 配置: {patch}")
    lines, newline, trailing = _read_patch(patch)
    candidate, action = plan_remove(lines)
    changed = candidate != lines
    result: dict = {
        "action": action,
        "changed": changed,
        "dry_run": bool(dry_run),
        "patch": str(patch),
        "backup": "",
        "restart_hint": RESTART_HINT,
    }
    if not changed:
        return result
    if dry_run:
        return result
    result["backup"] = _backup(patch)
    _write_patch(patch, candidate, newline, trailing)
    return result


def _parse_entry(lines: list[str]) -> dict[str, str]:
    """从标记段里解析出 command/cwd/serverName/toolCallTimeoutMs/module/mode。"""
    block = find_marker_block(lines)
    if block is None:
        return {}
    begin, end = block
    entry: dict[str, str] = {}
    keys = ("serverName", "transport", "command", "cwd", "toolCallTimeoutMs")
    for line in lines[begin:end + 1]:
        stripped = line.strip()
        for key in keys:
            prefix = f"{key}:"
            if stripped.startswith(prefix):
                entry[key] = _unquote(stripped[len(prefix):].strip())
        if stripped.startswith("- "):
            candidate = stripped[2:].strip()
            if candidate in MODULE_TO_MODE:
                entry["module"] = candidate
                entry["mode"] = MODULE_TO_MODE[candidate]
    return entry


def _package_importable(python: str, module: str = "dah.mcp_server") -> tuple[bool, str]:
    """真跑一次子进程验证 `import dah, <module>` 可导入。"""
    command = [python, "-c", f"import dah, {module}; print(dah.__version__)"]
    try:
        completed = subprocess.run(
            command,
            cwd=str(_REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    stdout = completed.stdout.decode("utf-8", "replace").strip()
    stderr = completed.stderr.decode("utf-8", "replace").strip()
    if completed.returncode != 0:
        return False, (stderr or stdout or f"退出码 {completed.returncode}")[-500:]
    return True, stdout[-200:]


def check(
    home: str | Path, profile: str, *, python: str | None = None, mode: str | None = None
) -> dict:
    """检查安装状态、结构、模式一致性、python 路径与模块可导入性。"""
    patch = _resolve_patch(home, profile)
    result: dict = {
        "patch": str(patch),
        "installed": False,
        "structure_ok": False,
        "mode_ok": False,
        "mode": "",
        "module": "",
        "expected_mode": mode or DEFAULT_MODE,
        "python": "",
        "python_ok": False,
        "package_ok": False,
        "package_detail": "",
        "cwd": "",
        "cwd_ok": False,
        "problems": [],
    }
    if not patch.is_file():
        result["problems"].append(f"找不到 DSH 配置: {patch}")
        return result
    try:
        lines, _newline, _trailing = _read_patch(patch)
        marker = find_marker_block(lines)
        insert_block = find_insert_block(lines)
        entry = _parse_entry(lines)
        detected_module = entry.get("module", "")
        detected_mode = entry.get("mode", "")
        expected_mode = mode or detected_mode or DEFAULT_MODE
        if expected_mode not in SERVER_MODULES:
            expected_mode = DEFAULT_MODE
        expected_module = SERVER_MODULES[expected_mode]
        result["mode"] = detected_mode
        result["module"] = detected_module
        result["expected_mode"] = expected_mode
        result["mode_ok"] = bool(detected_module) and detected_module == expected_module
        result["installed"] = marker is not None and bool(entry)
        result["python"] = entry.get("command", "")
        result["cwd"] = entry.get("cwd", "")
        result["python_ok"] = bool(result["python"]) and Path(result["python"]).is_file()
        result["cwd_ok"] = bool(result["cwd"]) and Path(result["cwd"]).is_dir()

        problems: list[str] = []
        if marker is None:
            problems.append("未找到 dah-mcp 标记段（尚未安装）")
        if insert_block is None:
            problems.append("配置里找不到 `- insert:` 块")
        elif marker is not None:
            begin, end = marker
            if not (insert_block[0] < begin < insert_block[1]):
                problems.append("标记段不在 `- insert:` 块内（缩进/位置不对）")
            if not lines[begin].startswith(ITEM_INDENT):
                problems.append("标记段缩进与列表项不对齐")
        if marker is not None:
            has_slm = any("mcp-slm-tools" in line for line in lines)
            if not has_slm:
                problems.append("原有 mcp-slm-tools 条目丢失")
            if not any("serverName: dah" in line for line in lines[begin:end + 1]):
                problems.append("条目缺少 serverName: dah")
            if not detected_module:
                problems.append(f"条目缺少 `-m <module>` 启动参数（应含 {expected_module}）")
            elif not result["mode_ok"]:
                problems.append(
                    f"条目模式={detected_mode or '未知'}（{detected_module}）"
                    f"与期望模式={expected_mode}（{expected_module}）不一致"
                )
        if result["python"] and not result["python_ok"]:
            problems.append(f"python 解释器不存在: {result['python']}")
        if result["cwd"] and not result["cwd_ok"]:
            problems.append(f"cwd 目录不存在: {result['cwd']}")

        checker_python = str(python or entry.get("command") or paths.find_python())
        module_to_check = detected_module if detected_module in MODULE_TO_MODE else expected_module
        if Path(checker_python).is_file():
            package_ok, package_detail = _package_importable(checker_python, module_to_check)
        else:
            package_ok, package_detail = False, f"解释器不存在: {checker_python}"
        result["package_ok"] = bool(package_ok)
        result["package_detail"] = package_detail
        if not package_ok:
            problems.append(f"dah 包/模块不可导入（{checker_python} {module_to_check}）: {package_detail[:200]}")
        result["structure_ok"] = bool(marker is not None and insert_block is not None and not any(
            "不在" in problem or "缩进" in problem or "丢失" in problem or "缺少" in problem or "不一致" in problem
            for problem in problems
        ))
        result["problems"] = problems
    except InstallError as exc:
        result["problems"].append(str(exc))
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_human(action: str, result: dict) -> None:
    if action == "install":
        if result.get("dry_run"):
            print(f"[dry-run] 将写入 {result['patch']}（未落盘）")
            print(f"[dry-run] 计划动作: {result['action']}，模式: {result.get('mode')}"
                  f"（{result.get('module')}），python={result['python']}")
            print(f"[dry-run] 预览内容:\n{result.get('content_preview', '')}")
            return
        if not result.get("changed"):
            print(f"[install] 已是最新，无需改动: {result['patch']}"
                  f"（{result['action']}，模式: {result.get('mode')}）")
        else:
            print(f"[install] 已安装 DAH MCP server → {result['patch']}"
                  f"（动作: {result['action']}，模式: {result.get('mode')}）")
            print(f"  - 条目: {ENTRY_ID}（serverName: {SERVER_NAME}, transport: stdio）")
            print(f"  - 命令: {result['python']} -m {result.get('module')}")
            print(f"  - cwd: {result['cwd']}")
            print(f"  - 备份: {result['backup']}")
        print(RESTART_HINT)
    elif action == "remove":
        if result.get("dry_run"):
            print(f"[dry-run] 将从 {result['patch']} 删除标记段（未落盘），动作: {result['action']}")
            return
        if not result.get("changed"):
            print(f"[remove] 未安装或已移除，无需改动: {result['patch']}（{result['action']}）")
        else:
            print(f"[remove] 已删除 DAH MCP server 标记段 → {result['patch']}")
            print(f"  - 备份: {result['backup']}")
        print(RESTART_HINT)
    else:  # check
        print(f"[check] 配置: {result['patch']}")
        print(f"  - 是否已安装: {'是' if result['installed'] else '否'}")
        print(f"  - 模式: {result.get('mode') or '(未识别)'}（模块 {result.get('module') or '-'}；"
              f"期望 {result.get('expected_mode')}）")
        print(f"  - 结构完整: {'是' if result['structure_ok'] else '否'}")
        print(f"  - 模式一致: {'是' if result['mode_ok'] else '否'}")
        print(f"  - python: {result['python'] or '(未配置)'}（有效: {'是' if result['python_ok'] else '否'}）")
        print(f"  - dah 包可导入: {'是' if result['package_ok'] else '否'}"
              + (f"（{result['package_detail'][:200]}）" if result['package_detail'] else ""))
        print(f"  - cwd: {result['cwd'] or '(未配置)'}（有效: {'是' if result['cwd_ok'] else '否'}）")
        for problem in result.get("problems", []):
            print(f"  ! {problem}")
        if (result["installed"] and result["structure_ok"] and result["mode_ok"]
                and result["python_ok"] and result["package_ok"] and result["cwd_ok"]):
            print("结论: 安装有效。" + RESTART_HINT)
        else:
            print("结论: 尚未就绪（按上面的问题处理，或执行 --install）。")


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：退出码 0=成功/已就绪，1=失败/未就绪。"""
    parser = argparse.ArgumentParser(
        prog="install_mcp.py",
        description="把 DAH MCP server 幂等安装进 DSH profile（cordis.patch.yml）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true", help="安装/更新 mcp-dah 条目（幂等）")
    group.add_argument("--remove", action="store_true", help="删除 mcp-dah 标记段（幂等）")
    group.add_argument("--check", action="store_true", help="检查安装状态（默认动作）")
    parser.add_argument("--mode", choices=sorted(SERVER_MODULES), default="",
                        help=f"安装模式：group=2 工具省 token（默认 {DEFAULT_MODE}）/ full=23 工具")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不写文件、不备份")
    parser.add_argument("--home", default=str(paths.DSH_HOME), help=f"DSH 用户目录（默认 {paths.DSH_HOME}）")
    parser.add_argument("--profile", default=str(paths.DSH_PROFILE), help=f"DSH profile（默认 {paths.DSH_PROFILE}）")
    parser.add_argument("--python", default="", help="覆盖 python 解释器路径（默认 paths.find_python()）")
    parser.add_argument("--cwd", default="", help="覆盖 server 工作目录（默认仓库根目录）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（自动化用）")
    args = parser.parse_args(argv)

    action = "install" if args.install else "remove" if args.remove else "check"
    python = args.python or None
    cwd = args.cwd or None
    try:
        if action == "install":
            result = install(
                args.home, args.profile, python=python, cwd=cwd,
                mode=args.mode or DEFAULT_MODE, dry_run=args.dry_run,
            )
            ok = True
        elif action == "remove":
            result = remove(args.home, args.profile, dry_run=args.dry_run)
            ok = True
        else:
            result = check(args.home, args.profile, python=python, mode=args.mode or None)
            ok = bool(
                result["installed"]
                and result["structure_ok"]
                and result["mode_ok"]
                and result["python_ok"]
                and result["package_ok"]
                and result["cwd_ok"]
            )
    except InstallError as exc:
        if args.json:
            print(json.dumps({"ok": False, "action": action, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"[{action}] 失败: {exc}")
        return 1
    if args.json:
        payload = {"ok": bool(ok), "action": action, **result}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_human(action, result)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
