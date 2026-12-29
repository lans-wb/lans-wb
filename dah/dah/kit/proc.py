"""DAH Kit 受控进程执行：subprocess 的最小安全封装。

规则（与 `docs/TOOLBOX.md` §安全 一致）：

- **永远** `shell=False` + argv 列表：不拼字符串，从根上消灭命令注入；
- 工作目录必须在允许根内（默认 CWD / DATA_DIR / params.workspace）；
- 超时硬杀（默认 30s，上限 120s），输出上限截断（默认 200KB，防止刷爆上下文）；
- 危险动词/危险可执行文件走 `safety.is_dangerous_argv` 黑名单，默认列表外的可执行文件
  需要显式 `allow_any`；
- 不继承敏感环境变量（只传最小 env + 调用方显式给的）。
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import safety

#: 默认超时（秒）与上限
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 120.0

#: 单次输出上限（stdout/stderr 各自）
MAX_OUTPUT_BYTES = 200_000

#: 子进程只继承这些环境变量（其余一律不传，避免泄露密钥）
ENV_ALLOW = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "OS", "LANG", "LC_ALL", "PYTHONPATH", "PYTHONHOME", "PYTHONIOENCODING", "VIRTUAL_ENV",
    "NODE_PATH", "JAVA_HOME", "GOPATH", "CARGO_HOME", "RUSTUP_HOME", "SystemRoot",
)


def base_env(extra: Mapping[str, Any] | None = None) -> dict[str, str]:
    """构造最小环境变量集合（大小写不敏感地白名单过滤）。"""
    allowed = {name.upper() for name in ENV_ALLOW}
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        if name.upper() in allowed:
            env[name] = str(value)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    for name, value in (extra or {}).items():
        key = str(name)
        if not key or any(char in key for char in "=&|;<>`$\n\r"):
            continue
        env[key] = str(value)
    return env


def _decode(raw: bytes) -> str:
    """子进程输出解码：UTF-8 优先，失败退回 GBK/latin-1（Windows 中文控制台常见）。"""
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def run(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_OUTPUT_BYTES,
    params: Mapping[str, Any] | None = None,
    env_extra: Mapping[str, Any] | None = None,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    """执行命令并返回结构化结果（**不抛异常**，失败也在返回值里）。

    返回：`{ok, code, stdout, stderr, truncated, timeout, elapsed_ms, argv, cwd, policy}`
    """
    command = [str(item) for item in argv if str(item).strip()]
    started = time.perf_counter()
    result: dict[str, Any] = {
        "ok": False,
        "code": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
        "timeout": False,
        "elapsed_ms": 0.0,
        "argv": command,
        "cwd": "",
        "policy": "",
        "error": "",
        "error_kind": "",
    }
    if not command:
        result["policy"] = "argv 为空"
        return result

    denied = safety.is_dangerous_argv(command, params or {})
    if denied:
        result["policy"] = denied
        result["stderr"] = denied
        return result

    workdir, why = safety.resolve_exec_dir(cwd, params or {})
    if workdir is None:
        result["policy"] = why
        result["stderr"] = why
        return result
    result["cwd"] = str(workdir)

    limit = min(MAX_TIMEOUT, max(1.0, float(timeout or DEFAULT_TIMEOUT)))
    try:
        process = subprocess.Popen(
            command,
            cwd=str(workdir),
            env=base_env(env_extra),
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            text=False,
        )
    except (OSError, ValueError) as exc:
        # 注意：**这不是策略拒绝**。把"程序不存在/启动失败"塞进 policy 会让上层报
        # 「策略拒绝：启动失败：FileNotFoundError」，把环境问题说成安全问题（第 37 轮实测）。
        # 用独立字段 error 表达，并把原因分类好交给上层给可操作建议。
        if isinstance(exc, FileNotFoundError):
            result["error"] = f"找不到可执行文件：{command[0]}"
            result["error_kind"] = "not-found"
        else:
            result["error"] = f"启动失败：{type(exc).__name__}: {exc}"
            result["error_kind"] = "spawn"
        result["stderr"] = result["error"]
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return result

    timed_out = False
    try:
        out_raw, err_raw = process.communicate(
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            timeout=limit,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        try:
            out_raw, err_raw = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况
            out_raw, err_raw = b"", b""
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    result["timeout"] = timed_out
    result["code"] = process.returncode

    out_text, out_cut = _cut(_decode(out_raw or b""), max_bytes)
    err_text, err_cut = _cut(_decode(err_raw or b""), max_bytes)
    result.update(
        {
            "ok": (not timed_out) and process.returncode == 0,
            "stdout": out_text,
            "stderr": err_text,
            "truncated": bool(out_cut or err_cut),
        }
    )
    if timed_out:
        result["policy"] = f"超时 {limit:.0f}s 已强制终止"
    return result


def _cut(text: str, limit: int) -> tuple[str, bool]:
    """输出截断（保留头部，注明确实被截过）。"""
    limit = max(1024, int(limit))
    if len(text.encode("utf-8", errors="replace")) <= limit:
        return text, False
    raw = text.encode("utf-8", errors="replace")[:limit]
    return raw.decode("utf-8", errors="replace") + "\n…（输出已截断）", True


def which(name: str) -> str:
    """查可执行文件绝对路径（空=没装）。"""
    import shutil

    return shutil.which(str(name)) or ""


def versions(argv: Sequence[str], *, timeout: float = 8.0) -> dict[str, Any]:
    """跑 `<exe> --version` 取版本（用于 capability 探测，失败静默）。"""
    exe = which(argv[0]) if argv else ""
    if not exe:
        return {"ok": False, "path": "", "version": ""}
    result = run([exe, *list(argv[1:])], timeout=timeout, max_bytes=4096)
    text = (result.get("stdout") or result.get("stderr") or "").strip()
    return {"ok": bool(result.get("code") == 0), "path": exe, "version": text.splitlines()[0][:120] if text else ""}
