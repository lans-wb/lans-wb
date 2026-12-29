"""DAH Kit 安全策略：路径 / 大小 / 脱敏 / URL / 进程的统一门禁。

一条原则：**能力可以全，但越权不行**。所有家族必须走这里的函数，不许自己 `open()`/
`urlopen()`/`Popen()` 绕过：

- `resolve_read`  读：允许仓库/DATA_DIR/workspace 之外的普通文件（排障常常要读系统文件），
  但**硬拒**凭据目录（.ssh/.aws/.gnupg/.kube、浏览器密码库、SAM/NTDS）与私钥内容；
- `resolve_write` 写：只允许 `roots()`（CWD / DATA_DIR / params.workspace）之内，杜绝"工具
  悄悄改到系统目录"；删除一律进回收站（`trash()`），不做不可恢复的硬删；
- `redact`        输出脱敏：token/密码/私钥形状的串默认打码，避免把密钥复制进上下文；
- `check_url`     只允许 http/https，拒 cloud metadata（169.254.169.254 等）与保留地址；
- `is_dangerous_argv` 进程：默认可执行文件白名单 + 危险动词黑名单，`shell=False` 由 proc 保证。
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import paths

# ---------------------------------------------------------------------------
# 大小 / 数量上限（统一口径，家族不要自己乱定）
# ---------------------------------------------------------------------------
MAX_READ_BYTES = 8 << 20        # 单文件读取 8 MB
MAX_WRITE_BYTES = 32 << 20      # 单文件写入 32 MB
MAX_LIST_ENTRIES = 5000         # 目录/搜索条目上限
MAX_NET_BYTES = 8 << 20         # HTTP 响应体上限
MAX_PROC_BYTES = 200_000        # 子进程输出上限
MAX_TEXT_CHARS = 400_000        # 文本处理字符上限


# ---------------------------------------------------------------------------
# 允许根 / 敏感路径
# ---------------------------------------------------------------------------
def _norm(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):  # pragma: no cover - 极端路径
        return path.absolute()


def roots(params: Mapping[str, Any] | None = None) -> tuple[Path, ...]:
    """写操作允许根：params.workspace → CWD → DATA_DIR（保序去重）。"""
    out: list[Path] = []
    workspace = str((params or {}).get("workspace") or "").strip()
    if workspace:
        out.append(_norm(Path(workspace)))
    out.append(_norm(Path.cwd()))
    out.append(_norm(Path(paths.DATA_DIR)))
    unique: list[Path] = []
    for item in out:
        if item not in unique:
            unique.append(item)
    return tuple(unique)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


#: 敏感目录片段（小写、正斜杠规范化后匹配）
DENY_DIR_PARTS: tuple[str, ...] = (
    "/.ssh/", "/.gnupg/", "/.aws/", "/.kube/", "/.docker/", "/.azure/",
    "/windows/system32/config", "/windows/ntds",
    "/appdata/roaming/microsoft/protect", "/appdata/local/microsoft/credentials",
    "/google/chrome/user data", "/microsoft/edge/user data", "/mozilla/firefox/profiles",
    "/appdata/roaming/microsoft/vault", "/appdata/local/microsoft/windows/credentials",
)

#: 敏感文件名（小写精确匹配）
DENY_FILE_NAMES: frozenset[str] = frozenset(
    {
        "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "ntds.dit", "login data",
        "key4.db", "logins.json", "credentials.db", "sam", "security", "system",
        ".env.local", "master.key", "private.key",
    }
)

#: 私钥内容特征（命中即拒读，防外泄）
_PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----")


def deny_reason(path: Path) -> str:
    """返回拒读原因（空串=允许）。"""
    normalized = "/" + str(path).replace("\\", "/").lower().strip("/") + "/"
    for part in DENY_DIR_PARTS:
        if part in normalized:
            return f"命中敏感目录策略（{part.strip('/')}），拒绝读取凭据/密钥"
    name = path.name.lower()
    if name in DENY_FILE_NAMES:
        return f"命中敏感文件名策略（{name}），拒绝读取凭据/密钥"
    return ""


def looks_private_key(text: str) -> bool:
    """内容是否为私钥块（读取前用于硬拒）。"""
    return bool(_PRIVATE_KEY.search(str(text or "")))


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------
def resolve_read(raw: Any, params: Mapping[str, Any] | None = None) -> tuple[Path | None, str]:
    """解析待读路径：返回 (路径, 错误原因)。相对路径按 roots 第一个根解析。"""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "缺少 path（要读哪个文件？）"
    target = Path(text)
    if not target.is_absolute():
        base = roots(params)[0]
        target = base / target
    target = _norm(target)
    if target.is_dir():
        return None, f"这是目录不是文件：{target.name}（列表用 sub=list）"
    if not target.exists():
        return None, f"文件不存在：{target}"
    reason = deny_reason(target)
    if reason:
        return None, reason
    if target.stat().st_size > MAX_READ_BYTES:
        return None, f"文件过大（{target.stat().st_size / (1 << 20):.1f} MB > 8 MB），拒绝整读（可先 sub=stat/head）"
    return target, ""


def resolve_write(
    raw: Any,
    params: Mapping[str, Any] | None = None,
    *,
    create_parents: bool = True,
) -> tuple[Path | None, str]:
    """解析待写路径：必须落在 roots() 之内（防越权写系统目录）。"""
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "缺少 path（要写到哪？）"
    target = Path(text)
    if not target.is_absolute():
        target = roots(params)[0] / target
    target = _norm(target)
    if not any(_inside(target, root) for root in roots(params)):
        allowed = "、".join(str(item) for item in roots(params))
        return None, f"拒绝写入允许根之外：{target}（允许：{allowed}；用 params.workspace 指定项目根）"
    if target.exists() and target.is_dir():
        return None, f"目标是目录：{target.name}"
    if create_parents:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return None, f"无法创建父目录：{exc}"
    return target, ""


def resolve_exec_dir(raw: Any, params: Mapping[str, Any] | None = None) -> tuple[Path | None, str]:
    """解析子进程工作目录：必须在 roots() 内且存在。"""
    text = str(raw or "").strip()
    base = Path(text) if text else roots(params)[0]
    if not base.is_absolute():
        base = roots(params)[0] / base
    target = _norm(base)
    if not target.is_dir():
        return None, f"工作目录不存在：{target}"
    if not any(_inside(target, root) for root in roots(params)):
        return None, f"拒绝在允许根之外执行：{target}"
    return target, ""


def trash(path: Path) -> Path:
    """把文件移进回收站（DATA_DIR/trash/<时间>-<名字>），返回新路径。"""
    directory = Path(paths.DATA_DIR) / "trash"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = directory / f"{stamp}-{path.name}"
    index = 1
    while target.exists():
        target = directory / f"{stamp}-{index}-{path.name}"
        index += 1
    shutil.move(str(path), str(target))
    return target


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]{0,4000}?-----END [A-Z ]*PRIVATE KEY-----"), "[私钥已脱敏]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,})"), "sk-***"),
    (re.compile(r"\b(ghp_[A-Za-z0-9]{20,})"), "ghp_***"),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})"), "github_pat_***"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), "AKIA***"),
    (re.compile(r"\b(xox[baprs]-[A-Za-z0-9\-]{10,})"), "xox*-***"),
    (re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._\-]{16,})"), r"\1 ***"),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret)"
            r"(\s*[:=]\s*)([\"']?)([^\s\"',;]{6,})\3"
        ),
        r"\1\2***",
    ),
)

#: 环境变量里像密钥的名字（status 输出时打码）
SECRET_ENV = re.compile(r"(?i)(key|token|secret|passwd|password|credential|auth)")


def redact(text: Any, *, enabled: bool = True) -> tuple[str, int]:
    """输出脱敏：返回 (处理后文本, 命中次数)。enabled=False 时原样返回。"""
    raw = str(text or "")
    if not enabled or not raw:
        return raw, 0
    count = 0
    for pattern, replacement in REDACT_PATTERNS:
        raw, hits = pattern.subn(replacement, raw)
        count += hits
    return raw, count


def mask_value(name: str, value: str) -> str:
    """环境变量/配置值打码（保留长度感）。"""
    if not SECRET_ENV.search(str(name)):
        return value
    text = str(value)
    if len(text) <= 4:
        return "***"
    return text[:2] + "***" + text[-2:]


# ---------------------------------------------------------------------------
# URL / SSRF
# ---------------------------------------------------------------------------
METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata.google.internal", "metadata", "instance-data", "metadata.azure.com", "100.100.100.200"}
)


def check_url(raw: Any, *, allow_private: bool = True) -> tuple[str | None, str]:
    """校验 URL：只允许 http/https，拒 cloud metadata 与保留地址。返回 (url, 错误)。"""
    text = str(raw or "").strip()
    if not text:
        return None, "缺少 url"
    if len(text) > 2048:
        return None, "url 过长（>2048）"
    try:
        parsed = urllib.parse.urlsplit(text if "://" in text else "https://" + text)
    except ValueError as exc:
        return None, f"url 解析失败：{exc}"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, f"只允许 http/https，拒绝 {scheme or '空'}（file/ftp/gopher 等一律不行）"
    host = (parsed.hostname or "").lower()
    if not host:
        return None, "url 缺主机名"
    if host in METADATA_HOSTS:
        return None, f"拒绝访问云元数据地址：{host}（SSRF 防护）"
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError) as exc:
        return None, f"域名解析失败：{host}（{exc}）"
    for info in infos:
        address = info[4][0].split("%")[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return None, f"拒绝保留/链路本地地址：{address}（SSRF 防护）"
        if isinstance(ip, ipaddress.IPv4Address) and str(ip) in {"169.254.169.254", "100.100.100.200"}:
            return None, f"拒绝云元数据地址：{address}"
        if ip.is_private and not allow_private and not ip.is_loopback:
            return None, f"拒绝内网地址：{address}（allow_private=false）"
    return text, ""


# ---------------------------------------------------------------------------
# 进程策略
# ---------------------------------------------------------------------------
#: 默认允许的可执行文件（开发/构建/查询类）
EXEC_ALLOW: frozenset[str] = frozenset(
    {
        "python", "python3", "py", "pip", "pip3", "uv", "poetry", "pytest", "tox", "nox",
        "ruff", "mypy", "black", "isort", "flake8", "pylint", "coverage",
        "node", "npm", "npx", "pnpm", "yarn", "deno", "bun", "tsc", "eslint", "prettier", "vitest", "jest",
        "go", "gofmt", "cargo", "rustc", "rustfmt", "javac", "java", "jar", "mvn", "gradle", "dotnet",
        "gcc", "g++", "clang", "clang++", "cmake", "make", "ninja", "msbuild", "git",
        "ruby", "php", "perl", "lua", "sqlite3",
        "dir", "ls", "type", "cat", "where", "which", "find", "findstr", "grep", "rg", "head", "tail",
        "wc", "sort", "uniq", "cut", "tr", "echo", "pwd", "cd", "whoami", "hostname", "ver", "date",
        "tree", "tasklist", "netstat", "ipconfig", "nslookup", "ping", "tracert", "getmac", "chcp",
        "set", "env", "printenv",
    }
)

#: 绝对禁止（即使 allow_any=true 也不放行）
EXEC_DENY_EXES: frozenset[str] = frozenset(
    {
        "format", "diskpart", "bcdedit", "vssadmin", "reg", "sc", "shutdown", "reboot", "taskkill",
        "wmic", "netsh", "cipher", "takeown", "icacls", "sudo", "su", "doas", "chmod", "chown",
        "rm", "del", "erase", "rd", "rmdir", "mkfs", "mkfs.ext4", "dd", "curl", "wget", "cscript",
        "wscript", "mshta", "regsvr32", "rundll32", "schtasks", "at", "powershell", "pwsh", "cmd",
        "bash", "sh", "zsh", "ksh", "fish", "certutil", "bitsadmin", "netsh.exe",
    }
)

#: 危险命令行片段（拼在 argv 里也不放行）
EXEC_DENY_PATTERNS: tuple[str, ...] = (
    "-rf /", "rm -rf", "del /f", "del /s", "rd /s", "rmdir /s", "> /dev/sd", "mkfs.",
    "| sh", "| bash", "&& rm", "; rm", "/etc/passwd", "shadow", "invoke-webrequest",
    "invoke-expression", "downloadstring", "new-object net.webclient", "iex(", "eval(",
    "netsh advfirewall", "reg add", "reg delete", "sc delete", "vssadmin delete", "bcdedit",
    "diskpart", "cipher /w", "taskkill /f", "chmod 777", "chown root", "ssh-keygen",
    "git push --force", "git reset --hard", "npm publish", "pip install --target /",
)


def _exe_name(token: str) -> str:
    name = os.path.basename(str(token).replace("\\", "/")).lower()
    for suffix in (".exe", ".com", ".bat", ".cmd", ".ps1", ".sh"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


#: shell 内建命令：它们**没有独立可执行文件**，只能由 shell 解释执行。
#: 第 37 轮实测的坑：这些名字出现在 EXEC_ALLOW 里（历史遗留），但 `argv=["echo","x"]` 会
#: `FileNotFoundError`，而旧代码把"启动失败"混进了 `policy` 字段，报成「策略拒绝」——
#: 把"环境里没有这个程序"说成"安全策略不允许"，会让人白排查半天。
SHELL_BUILTINS: frozenset[str] = frozenset(
    {
        "echo", "dir", "type", "set", "ver", "date", "cd", "pwd", "tree", "cls", "copy",
        "move", "ren", "del", "erase", "md", "mkdir", "rd", "rmdir", "more", "find",
        "findstr", "sort", "head", "tail", "cat", "ls", "grep", "rg", "wc", "uniq", "cut",
        "tr", "env", "printenv", "export", "source", "alias", "unalias", "history", "jobs",
    }
)


def builtin_hint(exe: str) -> str:
    """如果是 shell 内建，返回一句可操作的建议；否则返回空串。"""
    name = _exe_name(exe)
    if name not in SHELL_BUILTINS:
        return ""
    return (f"{name} 是 shell 内建命令，没有独立可执行文件（argv 直启找不到它）。"
            "等价做法：写脚本用 python -c/-m，或用 file/text/sys 里对应的子命令")


def is_dangerous_argv(argv: Sequence[str], params: Mapping[str, Any] | None = None) -> str:
    """返回拒绝原因（空串=允许执行）。"""
    if not argv:
        return "argv 为空"
    exe = _exe_name(argv[0])
    if exe in EXEC_DENY_EXES:
        return f"策略拒绝：{exe} 属于破坏性/提权命令（不可用 allow_any 绕过）"
    joined = " ".join(str(item) for item in argv).lower().replace("\\", "/")
    for pattern in EXEC_DENY_PATTERNS:
        if pattern in joined:
            return f"策略拒绝：命令含危险片段 {pattern!r}"
    allow_any = bool((params or {}).get("allow_any"))
    if exe not in EXEC_ALLOW and not allow_any:
        return f"策略拒绝：{exe} 不在默认白名单（确需执行请传 params.allow_any=true，并自行确认安全）"
    return ""


# ---------------------------------------------------------------------------
# 其它小工具
# ---------------------------------------------------------------------------
def clamp_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    """宽松整数解析 + 夹取。"""
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError, AttributeError):
        number = default
    return max(minimum, min(maximum, number))


def clamp_bytes(data: bytes, limit: int) -> tuple[bytes, bool]:
    """按字节上限截断（返回 (数据, 是否截断)）。"""
    if len(data) <= limit:
        return data, False
    return data[:limit], True


def safe_name(raw: Any, *, fallback: str = "item") -> str:
    """把任意文本变成安全文件名（去路径分隔符与控制字符）。"""
    text = str(raw or "").strip()
    cleaned = "".join(char if (char.isalnum() or char in "._- ") else "_" for char in text)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    return cleaned[:60] or fallback
