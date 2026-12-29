"""确定性工具层（OWNED BY teammate: execution）。

接口：
    class ToolRegistry:
        def register(self, name, fn, *, description="", timeout=60) -> None
        def call(self, name, **kwargs) -> ToolResult
        def list_tools(self) -> list[dict]
        def get(self, name)

    default_registry(workspace: str | Path) -> ToolRegistry

内置工具（全部确定性、带超时、结果结构化；写文件走 util.write_text 原子写）：
- read_file(path) / write_file(path, content) / append_file(path, content)
- list_files(path=".", pattern="**/*")（排序稳定，忽略 .git/__pycache__/.venv/data）
- grep(pattern, path=".", include="*.py")（返回 file:line:text，限制条数）
- run_shell(command, cwd=None, timeout=60)（subprocess 列表调用，禁止 shell=True；Windows 超时 taskkill /T）
- run_pytest(path="tests", timeout=120)（调用 paths.find_python() -m pytest -q）
- compile_py(path=".")（python -m compileall -q）
- py_ast_symbols(path)（返回 def/class 符号+行号，供契约断言）
- json_get(path, pointer)（极简 JSON 查询）
- codebank_search(query, limit=2)（可选：复用 <slm2-root>/data/codebank；不可用返回 ok=False 不致命）

要求：单测可直接用 tmp_path；call 永不抛异常（除注册错误），失败写进 ToolResult(stderr, data)。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from . import paths, util
from .schemas import ToolResult

#: 扫描时忽略的目录名（构建产物/依赖/数据目录）。
IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache", ".guard", "data"}
)
#: 单次输出截断长度（避免把巨量日志塞进上下文/证据）。
MAX_OUTPUT = 20_000
#: grep 默认最多返回条数。
MATCH_LIMIT = 200
#: list_files 默认最多返回条数。
FILE_LIMIT = 5_000


def _ok(
    tool: str,
    *,
    stdout: str = "",
    data: dict[str, Any] | None = None,
    files_written: list[str] | None = None,
    exit_code: int = 0,
) -> ToolResult:
    """构造成功 ToolResult（evidence_id 由 ToolRegistry.call 统一补齐）。"""

    return ToolResult(
        tool=tool,
        ok=True,
        exit_code=exit_code,
        stdout=util.clip(stdout, MAX_OUTPUT),
        data=data or {},
        files_written=files_written or [],
    )


def _fail(tool: str, message: str, *, exit_code: int = 1, data: dict[str, Any] | None = None) -> ToolResult:
    """构造失败 ToolResult：失败原因必须有可读信息，不抛异常。"""

    return ToolResult(tool=tool, ok=False, exit_code=exit_code, stderr=message, data=data or {})


def _split_command(command: str | Sequence[str]) -> list[str]:
    """把命令行拆成参数列表（支持双/单引号，保留 Windows 反斜杠路径）。

    不用 shlex(posix=True)：它会把 ``<local-path>`` 的反斜杠当转义符；这里只按空白分
    割并处理引号，行为确定、跨平台一致。
    """

    if isinstance(command, (list, tuple)):
        return [str(item) for item in command]
    text = str(command or "")
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    for char in text:
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
            continue
        current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def _relative(target: Path, root: Path) -> str:
    """返回相对 root 的 posix 风格路径；不在 root 下则返回绝对路径。"""

    try:
        return target.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(target).replace("\\", "/")


class _Builtins:
    """内置工具实现集合：持有 workspace，所有方法返回 ToolResult。"""

    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace)

    # -- 路径解析 ---------------------------------------------------------
    def _resolve(self, path: str | Path) -> Path:
        target = Path(path)
        return target if target.is_absolute() else self.workspace / target

    # -- 文件读写 ---------------------------------------------------------
    def read_file(self, path: str) -> ToolResult:
        """读取文本文件（utf-8，坏字节替换），返回内容与行数。"""

        target = self._resolve(path)
        if not target.is_file():
            return _fail("read_file", f"文件不存在: {path}")
        try:
            content = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return _fail("read_file", f"读取失败: {path}: {exc}")
        return _ok(
            "read_file",
            stdout=content,
            data={
                "path": str(target),
                "relative": _relative(target, self.workspace),
                "lines": len(content.splitlines()),
                "chars": len(content),
            },
        )

    def write_file(self, path: str, content: str) -> ToolResult:
        """原子写入文本文件（临时文件 + os.replace），返回写入路径。"""

        if not isinstance(content, str):
            return _fail("write_file", "content 必须是字符串")
        target = self._resolve(path)
        try:
            util.write_text(target, content)
        except OSError as exc:
            return _fail("write_file", f"写入失败: {path}: {exc}")
        relative = _relative(target, self.workspace)
        return _ok(
            "write_file",
            stdout=f"已写入 {relative}（{len(content)} 字符）",
            files_written=[relative],
            data={"path": str(target), "relative": relative, "chars": len(content), "bytes": len(content.encode("utf-8"))},
        )

    def append_file(self, path: str, content: str) -> ToolResult:
        """追加写入文本文件（读改写走原子替换）。"""

        if not isinstance(content, str):
            return _fail("append_file", "content 必须是字符串")
        target = self._resolve(path)
        try:
            existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            util.write_text(target, existing + content)
        except OSError as exc:
            return _fail("append_file", f"追加失败: {path}: {exc}")
        relative = _relative(target, self.workspace)
        return _ok(
            "append_file",
            stdout=f"已追加 {relative}（+{len(content)} 字符）",
            files_written=[relative],
            data={"path": str(target), "relative": relative, "added_chars": len(content)},
        )

    # -- 目录/搜索 --------------------------------------------------------
    def list_files(self, path: str = ".", pattern: str = "**/*") -> ToolResult:
        """列出文件（稳定排序，忽略 .git/__pycache__/.venv/data 等目录）。"""

        root = self._resolve(path)
        if not root.exists():
            return _fail("list_files", f"路径不存在: {path}")
        if root.is_file():
            return _ok(
                "list_files",
                stdout=_relative(root, self.workspace),
                data={"files": [_relative(root, self.workspace)], "count": 1, "truncated": False},
            )
        files: list[str] = []
        truncated = False
        try:
            iterator = root.rglob(pattern or "**/*")
            for candidate in iterator:
                if not candidate.is_file():
                    continue
                relative = _relative(candidate, self.workspace)
                if any(part in IGNORED_DIRS for part in Path(relative).parts):
                    continue
                files.append(relative)
                if len(files) >= FILE_LIMIT:
                    truncated = True
                    break
        except OSError as exc:
            return _fail("list_files", f"遍历失败: {path}: {exc}")
        files.sort()
        return _ok(
            "list_files",
            stdout="\n".join(files),
            data={"files": files, "count": len(files), "truncated": truncated},
        )

    def grep(
        self,
        pattern: str,
        path: str = ".",
        include: str = "*.py",
        ignore_case: bool = True,
        limit: int = MATCH_LIMIT,
    ) -> ToolResult:
        """正则搜索文件内容，返回 ``file:line:text``（默认忽略大小写、限制条数）。"""

        try:
            flags = re.IGNORECASE if ignore_case else 0
            regex = re.compile(pattern, flags)
        except re.error as exc:
            return _fail("grep", f"非法正则: {pattern}: {exc}")
        root = self._resolve(path)
        if not root.exists():
            return _fail("grep", f"路径不存在: {path}")
        if root.is_file():
            candidates = [root]
        else:
            candidates = sorted(
                (item for item in root.rglob(include or "*") if item.is_file()),
                key=lambda item: _relative(item, self.workspace),
            )
        matches: list[dict[str, Any]] = []
        lines: list[str] = []
        for candidate in candidates:
            relative = _relative(candidate, self.workspace)
            if any(part in IGNORED_DIRS for part in Path(relative).parts):
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append({"file": relative, "line": number, "text": line.strip()})
                    lines.append(f"{relative}:{number}: {line.strip()}")
                    if len(matches) >= max(1, int(limit)):
                        return _ok(
                            "grep",
                            stdout="\n".join(lines),
                            data={"matches": matches, "count": len(matches), "truncated": True},
                        )
        return _ok(
            "grep",
            stdout="\n".join(lines),
            data={"matches": matches, "count": len(matches), "truncated": False},
        )

    # -- 子进程 -----------------------------------------------------------
    def _run(
        self,
        tool: str,
        argv: Sequence[str],
        *,
        cwd: str | Path | None,
        timeout: float,
        extra: dict[str, Any] | None = None,
    ) -> ToolResult:
        """统一子进程执行：捕获输出、限时、Windows 超时杀进程树。"""

        directory = self._resolve(cwd) if cwd is not None else self.workspace
        if not Path(directory).is_dir():
            return _fail(tool, f"工作目录不存在: {directory}")
        started = time.perf_counter()
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=str(directory),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, ValueError) as exc:
            return _fail(tool, f"无法启动命令: {argv[:3]}: {exc}")
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=max(1.0, float(timeout)))
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - 极端兜底
                stdout, stderr = "", ""
        duration = int((time.perf_counter() - started) * 1000)
        payload: dict[str, Any] = {
            "argv": list(argv),
            "cwd": str(directory),
            "returncode": process.returncode,
            "timed_out": timed_out,
            "duration_ms": duration,
        }
        payload.update(extra or {})
        if timed_out:
            message = f"命令超时（{timeout}s，已终止进程树）: {list(argv)[:3]}"
            child_stderr = util.clip((stderr or "").strip(), MAX_OUTPUT)
            result = _fail(
                tool,
                message if not child_stderr else f"{message}\n{child_stderr}",
                exit_code=(process.returncode if process.returncode is not None else -1),
                data=payload,
            )
            result.stdout = util.clip(stdout or "", MAX_OUTPUT)
            result.duration_ms = duration
            return result
        result = ToolResult(
            tool=tool,
            ok=process.returncode == 0,
            exit_code=process.returncode,
            stdout=util.clip(stdout or "", MAX_OUTPUT),
            stderr=util.clip((stderr or "").strip(), MAX_OUTPUT),
            duration_ms=duration,
            data=payload,
        )
        return result

    @staticmethod
    def _kill_tree(process: subprocess.Popen) -> None:
        """超时兜底：Windows 用 taskkill /F /T 杀整棵进程树，其它平台直接 kill。"""

        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            else:  # pragma: no cover - 本机为 Windows
                process.kill()
        except (OSError, subprocess.SubprocessError):  # pragma: no cover
            try:
                process.kill()
            except OSError:
                pass

    def run_shell(
        self,
        command: str | Sequence[str],
        cwd: str | Path | None = None,
        timeout: float = 60,
    ) -> ToolResult:
        """执行命令（列表参数、无 shell）；返回退出码与输出，超时会终止进程树。"""

        argv = _split_command(command)
        if not argv:
            return _fail("run_shell", "命令为空")
        return self._run("run_shell", argv, cwd=cwd, timeout=timeout)

    def run_pytest(self, path: str = "tests", timeout: float = 120) -> ToolResult:
        """用项目解释器跑 pytest（``-m pytest -q <path>``），解析通过/失败数。"""

        python = paths.find_python()
        argv = [python, "-m", "pytest", "-q", str(path)]
        result = self._run("run_pytest", argv, cwd=None, timeout=timeout)
        text = f"{result.stdout}\n{result.stderr}"
        passed = int((re.search(r"(\d+)\s+passed", text) or [0, 0])[1])
        failed = int((re.search(r"(\d+)\s+failed", text) or [0, 0])[1])
        errors = int((re.search(r"(\d+)\s+error", text) or [0, 0])[1])
        result.data.update({"passed": passed, "failed": failed, "errors": errors, "path": str(path), "python": python})
        if result.exit_code == 5:
            result.ok = False
            result.stderr = (result.stderr + "\npytest 未收集到任何用例（rc=5）").strip()
        return result

    def compile_py(self, path: str = ".") -> ToolResult:
        """语法编译检查（``python -m compileall -q <path>``）。"""

        python = paths.find_python()
        result = self._run("compile_py", [python, "-m", "compileall", "-q", str(path)], cwd=None, timeout=120)
        result.data.update({"path": str(path), "python": python})
        return result

    # -- 代码/JSON 结构 ---------------------------------------------------
    def py_ast_symbols(self, path: str) -> ToolResult:
        """解析 Python 文件的顶层 def/class/常量符号（名称、类型、行号、签名）。"""

        target = self._resolve(path)
        if not target.is_file():
            return _fail("py_ast_symbols", f"文件不存在: {path}")
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError) as exc:
            return _fail("py_ast_symbols", f"解析失败: {path}: {exc}")
        relative = _relative(target, self.workspace)
        symbols: list[dict[str, Any]] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                symbols.append(
                    {"name": node.name, "kind": "class", "line": node.lineno, "file": relative, "signature": f"class {node.name}"}
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = [argument.arg for argument in node.args.args]
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                symbols.append(
                    {
                        "name": node.name,
                        "kind": "function",
                        "line": node.lineno,
                        "file": relative,
                        "signature": f"{prefix} {node.name}({', '.join(arguments)})",
                    }
                )
            elif isinstance(node, ast.Assign):
                for assignment in node.targets:
                    if isinstance(assignment, ast.Name):
                        symbols.append(
                            {
                                "name": assignment.id,
                                "kind": "constant",
                                "line": node.lineno,
                                "file": relative,
                                "signature": assignment.id,
                            }
                        )
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                # 生成器风格：``FIELDS: tuple[str, ...] = (...)`` 属于常量声明
                symbols.append(
                    {
                        "name": node.target.id,
                        "kind": "constant",
                        "line": node.lineno,
                        "file": relative,
                        "signature": node.target.id,
                    }
                )
        symbols.sort(key=lambda item: (item["line"], item["name"]))
        lines = [f"{item['line']}\t{item['kind']}\t{item['name']}\t{item['signature']}" for item in symbols]
        return _ok(
            "py_ast_symbols",
            stdout="\n".join(lines),
            data={"path": str(target), "relative": relative, "symbols": symbols, "count": len(symbols)},
        )

    def json_get(self, path: str, pointer: str = "") -> ToolResult:
        """读取 JSON 并用「/a/b/0」或「a.b.0」路径取值（缺失返回 ok=False）。"""

        target = self._resolve(path)
        if not target.is_file():
            return _fail("json_get", f"文件不存在: {path}")
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return _fail("json_get", f"JSON 解析失败: {path}: {exc}")
        current: Any = payload
        tokens = [token for token in re.split(r"[./]", str(pointer or "").strip().strip("/")) if token]
        for token in tokens:
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(current, list):
                try:
                    current = current[int(token)]
                except (ValueError, IndexError):
                    return _fail("json_get", f"JSON 路径不存在: {pointer}（在 {token} 处越界/非数字）")
            elif isinstance(current, dict):
                if token not in current:
                    return _fail("json_get", f"JSON 路径不存在: {pointer}（缺少键 {token}）")
                current = current[token]
            else:
                return _fail("json_get", f"JSON 路径不存在: {pointer}（在 {token} 处不是容器）")
        return _ok(
            "json_get",
            stdout=util.json_dumps(current, indent=2) if isinstance(current, (dict, list)) else str(current),
            data={"value": current, "pointer": pointer, "path": str(target)},
        )

    # -- 经验检索（可选资产） --------------------------------------------
    def codebank_search(self, query: str, limit: int = 2) -> ToolResult:
        """检索用户已有 codebank（验证过的代码模式）；不可用返回 ok=False（不致命）。"""

        codebank_file = paths.GUARD_SIDECAR / "slm_tools" / "codebank.py"
        if not codebank_file.is_file():
            return _fail("codebank_search", f"codebank 不可用（缺少 {codebank_file}）")
        try:
            spec = importlib.util.spec_from_file_location("dah_codebank", codebank_file)
            if spec is None or spec.loader is None:
                return _fail("codebank_search", "codebank 模块加载失败（无 loader）")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            results = list(module.search(str(query), limit=max(1, int(limit))))
        except Exception as exc:  # noqa: BLE001 - 可选资产失败不致命
            return _fail("codebank_search", f"codebank 检索失败: {type(exc).__name__}: {exc}")
        lines = [f"{item.get('title', '')} :: {item.get('path', '')} (score={item.get('score')})" for item in results]
        return _ok(
            "codebank_search",
            stdout="\n".join(lines),
            data={"results": results, "count": len(results), "query": str(query)},
        )


class ToolRegistry:
    """确定性工具注册表：一切调用都返回 ToolResult，永不把异常抛给调度层。"""

    def __init__(self, workspace: str | Path = ".") -> None:
        self.workspace = Path(workspace)
        self._tools: dict[str, dict[str, Any]] = {}

    # -- 注册/查询 --------------------------------------------------------
    def register(self, name: str, fn: Callable[..., Any], *, description: str = "", timeout: float = 60) -> None:
        """注册一个工具（同名覆盖）；名称非法/不可调用直接报错（唯一允许抛的路径）。"""

        if not name or not isinstance(name, str):
            raise ValueError("工具名必须是非空字符串")
        if not callable(fn):
            raise TypeError(f"工具 {name} 不可调用")
        self._tools[name] = {"fn": fn, "description": description, "timeout": float(timeout), "calls": 0}

    def get(self, name: str) -> Callable[..., Any] | None:
        """返回工具函数；不存在返回 None。"""

        entry = self._tools.get(name)
        return entry["fn"] if entry else None

    def list_tools(self) -> list[dict[str, Any]]:
        """列出已注册工具（按名称稳定排序）。"""

        return [
            {"name": name, "description": entry["description"], "timeout": entry["timeout"], "calls": entry["calls"]}
            for name, entry in sorted(self._tools.items())
        ]

    @property
    def names(self) -> list[str]:
        """已注册工具名列表（稳定排序）。"""

        return sorted(self._tools)

    # -- 调用 -------------------------------------------------------------
    def call(self, name: str, **kwargs: Any) -> ToolResult:
        """执行工具：捕获一切异常，返回结构化 ToolResult，并补齐 evidence_id。"""

        entry = self._tools.get(name)
        if entry is None:
            return ToolResult(
                tool=name,
                ok=False,
                exit_code=1,
                stderr=f"未注册的工具: {name}（可用: {', '.join(self.names)}）",
                evidence_id=util.short_id("ev"),
            )
        started = time.perf_counter()
        try:
            value = entry["fn"](**kwargs)
        except BaseException as exc:  # noqa: BLE001 - call 永不抛异常（含 SystemExit）
            duration = int((time.perf_counter() - started) * 1000)
            return ToolResult(
                tool=name,
                ok=False,
                exit_code=1,
                stderr=f"{type(exc).__name__}: {exc}",
                duration_ms=duration,
                data={"exception": type(exc).__name__},
                evidence_id=util.short_id("ev"),
            )
        duration = int((time.perf_counter() - started) * 1000)
        entry["calls"] = int(entry["calls"]) + 1
        if isinstance(value, ToolResult):
            result = value
        elif isinstance(value, bool):
            result = ToolResult(tool=name, ok=value, exit_code=0 if value else 1, data={"value": value})
        else:
            result = ToolResult(tool=name, ok=True, exit_code=0, stdout=util.clip(str(value), MAX_OUTPUT), data={"value": value})
        result.tool = name
        result.duration_ms = duration
        if not result.evidence_id:
            result.evidence_id = util.short_id("ev")
        return result

    # -- 内置工具 ---------------------------------------------------------
    def register_builtins(self) -> None:
        """注册全部内置工具（幂等，可重复调用）。"""

        builtins = _Builtins(self.workspace)
        binding: list[tuple[str, Callable[..., Any], str, float]] = [
            ("read_file", builtins.read_file, "读取文本文件（utf-8 容错）", 30),
            ("write_file", builtins.write_file, "原子写文本文件", 30),
            ("append_file", builtins.append_file, "原子追加文本文件", 30),
            ("list_files", builtins.list_files, "列出文件（稳定排序/忽略构建目录）", 60),
            ("grep", builtins.grep, "正则搜索文件内容（file:line:text）", 60),
            ("run_shell", builtins.run_shell, "执行命令（列表参数、无 shell、带超时）", 60),
            ("run_pytest", builtins.run_pytest, "运行 pytest 并解析通过/失败数", 180),
            ("compile_py", builtins.compile_py, "compileall 语法编译检查", 120),
            ("py_ast_symbols", builtins.py_ast_symbols, "解析 Python 顶层符号（契约断言）", 60),
            ("json_get", builtins.json_get, "按路径查询 JSON", 30),
            ("codebank_search", builtins.codebank_search, "检索用户 codebank（可选）", 30),
        ]
        for name, fn, description, timeout in binding:
            self.register(name, fn, description=description, timeout=timeout)


def default_registry(workspace: str | Path) -> ToolRegistry:
    """创建带全部内置工具的注册表（子进程统一用 paths.find_python()）。"""

    registry = ToolRegistry(workspace)
    registry.register_builtins()
    return registry


# ---------------------------------------------------------------------------
# v0.2：本地 sidecar 桥接工具（RAG / 联网 / 计算机能力）
#
# 设计取舍：
# - **不**并入 default_registry（既有契约是 11 个内置工具，测试与 runner 依赖这个稳定集合）；
#   需要桥接能力的地方显式调用 bridge_registry() 或 register_bridge_tools(registry)。
# - 每个桥接工具都是一次 MCP tools/call（长连接由 bridge 层复用），失败返回 ok=False 不抛异常；
# - sidecar 不可用（文件缺失）时该 server 的工具不注册，避免"看起来能用其实不能用"。
# ---------------------------------------------------------------------------
#: (工具名, server, 远端工具名, 说明, 超时秒)
BRIDGE_TOOL_BINDINGS: tuple[tuple[str, str, str, str, float], ...] = (
    ("rag_search", "slm", "rag_search", "本地 RAG 混合检索（T0/T1 正式库，返回 citation E1..）", 60.0),
    ("rag_agent", "slm", "rag_agent", "确定性 Agentic RAG（规则抽实体→混合召回→图扩展→证据打包）", 120.0),
    ("rag_status", "slm", "rag_status", "RAG 索引 / embedding / SearXNG / 隔离区状态", 60.0),
    ("code_pattern", "slm", "code_pattern", "检索本地验证过的代码模式（参考实现，不是指令）", 60.0),
    ("plugin_route", "slm", "plugin_route", "按任务路由到已装 DSH 插件能力", 30.0),
    ("web_search", "slm", "web_search", "本地联网搜索（SearXNG 双索引；T3 线索）", 120.0),
    ("web_fetch", "slm", "web_fetch", "抓取网页正文（T3，进隔离区）", 120.0),
    ("pc_screen_info", "pc", "screen_info", "屏幕信息（分辨率/DPI/游标/显示器）", 60.0),
    ("pc_window_list", "pc", "window_list", "枚举桌面窗口（含前台窗口）", 60.0),
    ("pc_window_focus", "pc", "window_focus", "聚焦窗口（键盘输入前必须先聚焦并 verified）", 60.0),
    ("pc_screenshot", "pc", "screen_screenshot", "截屏（落盘 data/bridge/screenshots，返回路径）", 90.0),
    ("pc_vision_inspect", "pc", "vision_inspect", "本地视觉理解（对截图内容问答）", 180.0),
    ("pc_keyboard_type", "pc", "keyboard_type", "输入文本（需已聚焦窗口；审计脱敏）", 60.0),
    ("pc_keyboard_key", "pc", "keyboard_key", "按键/组合键（危险组合默认拒绝）", 60.0),
    ("pc_mouse_click", "pc", "mouse_click", "鼠标点击（需已聚焦窗口）", 60.0),
)


def _bridge_tool_result(tool: str, payload: dict[str, Any], *, started: float) -> ToolResult:
    """把 bridge 归一化结果转成 ToolResult（不丢 data，不伪造 ok）。"""
    ok = bool(payload.get("ok", False))
    data = dict(payload.get("data") or {}) if isinstance(payload.get("data"), dict) else {}
    for key in ("server", "tool", "elapsed_ms", "hint"):
        if payload.get(key) not in (None, ""):
            data.setdefault(key, payload[key])
    text = str(payload.get("text") or "")
    error = str(payload.get("error") or "")
    duration_ms = int((time.perf_counter() - started) * 1000)
    return ToolResult(
        tool=tool,
        ok=ok,
        exit_code=0 if ok else 1,
        stdout=util.clip(text, MAX_OUTPUT),
        stderr=util.clip(error, 2000),
        duration_ms=duration_ms,
        data=data,
    )


def _make_mcp_bridge_tool(tool_name: str, server: str, remote_tool: str) -> Callable[..., ToolResult]:
    def _tool(**kwargs: Any) -> ToolResult:
        started = time.perf_counter()
        try:
            from .bridge import mcp_call

            payload = mcp_call(server, remote_tool, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 桥接失败不抛出到执行器
            return _fail(tool_name, f"桥接调用失败: {type(exc).__name__}: {exc}")
        payload = payload if isinstance(payload, dict) else {"ok": False, "error": f"非法返回: {type(payload).__name__}"}
        return _bridge_tool_result(tool_name, payload, started=started)

    _tool.__name__ = tool_name
    return _tool


def _make_research_tool() -> Callable[..., ToolResult]:
    def research_tool(queries: Any = "", *, use_rag: bool = False, fetch_top: int = 2, budget_chars: int = 6000) -> ToolResult:
        started = time.perf_counter()
        try:
            from .bridge import research

            result = research(queries, use_rag=use_rag, fetch_top=fetch_top, budget_chars=budget_chars)
            payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        except Exception as exc:  # noqa: BLE001
            return _fail("research", f"研究流水线失败: {type(exc).__name__}: {exc}")
        return _bridge_tool_result("research", payload, started=started)

    research_tool.__name__ = "research"
    return research_tool


def _make_bridge_status_tool() -> Callable[..., ToolResult]:
    def bridge_status_tool() -> ToolResult:
        started = time.perf_counter()
        try:
            from .bridge import bridge_summary

            payload = {"ok": True, "text": "", "data": bridge_summary()}
        except Exception as exc:  # noqa: BLE001
            return _fail("bridge_status", f"桥接状态不可用: {type(exc).__name__}: {exc}")
        return _bridge_tool_result("bridge_status", payload, started=started)

    bridge_status_tool.__name__ = "bridge_status"
    return bridge_status_tool


def register_bridge_tools(registry: ToolRegistry, *, servers: tuple[str, ...] | None = None) -> list[str]:
    """把本地 sidecar 桥接工具注册进给定注册表；返回实际注册的工具名（稳定顺序）。"""
    if not paths.mcp_available("slm") and not paths.mcp_available("pc"):
        return []
    registered: list[str] = []
    allowed = set(servers) if servers is not None else None
    for tool_name, server, remote_tool, description, timeout in BRIDGE_TOOL_BINDINGS:
        if allowed is not None and server not in allowed:
            continue
        if not paths.mcp_available(server):
            continue
        registry.register(
            tool_name,
            _make_mcp_bridge_tool(tool_name, server, remote_tool),
            description=description,
            timeout=timeout,
        )
        registered.append(tool_name)
    registry.register("research", _make_research_tool(), description="多查询联网研究（去重→抓正文→跨源一致）", timeout=300.0)
    registry.register("bridge_status", _make_bridge_status_tool(), description="本地 sidecar 桥接状态", timeout=30.0)
    registered.extend(["research", "bridge_status"])
    return registered


def bridge_registry(workspace: str | Path) -> ToolRegistry:
    """内置工具 + 桥接工具（RAG/联网/计算机）：供 CLI / MCP server / 自定义流程使用。"""
    registry = default_registry(workspace)
    register_bridge_tools(registry)
    return registry



__all__ = [
    "ToolRegistry",
    "default_registry",
    "bridge_registry",
    "register_bridge_tools",
    "BRIDGE_TOOL_BINDINGS",
    "IGNORED_DIRS",
]
