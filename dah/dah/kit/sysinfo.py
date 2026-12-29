"""dah/kit/sysinfo.py — 系统家族：系统信息 / 磁盘 / 内存 / 进程 / 端口 / 环境变量 / 命令定位 / 受控执行 / 剪贴板。

为什么要在一个"Agent 工具组"里做系统信息：排障时最常见的问题是"这台机器到底是什么环境"——
Python 装哪了、端口被谁占了、磁盘还剩多少、命令在不在 PATH 里、进程有没有卡住。
这些全部确定性可查，不需要模型猜，也不该让模型去写一段 PowerShell。

安全：`exec` 走 `proc.run`（`shell=False` + 可执行文件白名单 + 危险片段黑名单 + 超时 + 输出上限）；
`env` 对密钥类变量打码（safety.mask_value）；`clip` 只在本机剪贴板读写。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from typing import Any

from . import proc
from . import result as R
from . import safety
from .spec import Spec, Sub

#: exec 默认超时（秒）
DEFAULT_TIMEOUT = 30.0

#: 进程/端口最多显示条数
MAX_ROWS = 40

SPEC = Spec(
    name="sys",
    subs=(
        Sub("info", "系统概览（OS/CPU/内存/磁盘/Python/主机名）", ""),
        Sub("disk", "磁盘空间（各分区）", "path?"),
        Sub("mem", "内存占用（总量/可用/占用率）", ""),
        Sub("proc", "进程列表/按名字过滤（按内存排序）", "query?, limit?"),
        Sub("port", "端口监听/占用与 PID 对应", "port?, limit?"),
        Sub("env", "环境变量（密钥类打码，可按前缀过滤）", "prefix?, all?"),
        Sub("which", "命令路径与版本", "names"),
        Sub("exec", "受控执行命令（白名单/超时/输出上限）", "argv?, text?, cwd?, timeout?"),
        Sub("clip", "读写剪贴板（Windows）", "op?, text?"),
    ),
    when="系统信息/磁盘/内存/进程/端口/环境变量/命令执行/剪贴板",
    args="sub?, query?, port?, prefix?, names?, argv?, text?, cwd?, timeout?",
    example='{"action":"sys","params":{"sub":"port","port":8092}}',
    keywords={
        "系统信息": 3, "内存占用": 3, "磁盘空间": 3, "进程列表": 3, "端口占用": 3,
        "环境变量": 3, "命令路径": 3, "执行命令": 3, "跑命令": 3, "剪贴板": 3,
        "复制到剪贴板": 3, "主机名": 3, "cpu": 3, "谁占了": 2, "进程名": 2,
    },
    module=__name__,
    cost="fast",
    safety=("sys:info", "proc:spawn", "clipboard"),
    notes="exec 走 proc.run（shell=False + 白名单/黑名单，shell 内建如 echo/dir 没有独立 exe 不可直启）；env 默认打码（正文与 data 都打码）；clip 仅 Windows",
)


# ---------------------------------------------------------------------------
# 平台基础
# ---------------------------------------------------------------------------
def _windows() -> bool:
    return os.name == "nt"


def _memory() -> dict[str, Any]:
    """内存信息（Windows 用 ctypes，Linux 读 /proc/meminfo）。"""
    if _windows():
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return {
                    "total": int(status.ullTotalPhys),
                    "available": int(status.ullAvailPhys),
                    "percent": int(status.dwMemoryLoad),
                }
        except Exception:  # noqa: BLE001 - 探测失败走 /proc 兜底
            pass
    try:
        values: dict[str, int] = {}
        for line in open("/proc/meminfo", encoding="utf-8", errors="replace"):
            key, _, rest = line.partition(":")
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values[key.strip()] = int(parts[0]) * 1024
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", values.get("MemFree", 0))
        return {"total": total, "available": available,
                "percent": round((total - available) / total * 100) if total else 0}
    except (OSError, ValueError, ZeroDivisionError):
        return {}


def _python() -> str:
    return f"{platform.python_implementation()} {platform.python_version()}"


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def _info(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    mem = _memory()
    disks = _disk_rows()
    key = [
        f"OS：{platform.system()} {platform.release()}（{platform.machine()}）",
        f"主机：{platform.node()}　用户：{os.environ.get('USERNAME') or os.environ.get('USER') or '?'}",
        f"CPU：{os.cpu_count() or '?'} 核　Python：{_python()}（{sys.executable}）",
    ]
    if mem:
        key.append(f"内存：{R.size(mem['total'])} 总 / {R.size(mem['available'])} 可用（占用 {mem['percent']}%）")
    if disks:
        key.append(f"磁盘：{disks[0][0]} {disks[0][3]} 可用 / {disks[0][1]} 总")
    key.append(f"工作目录：{os.getcwd()}")
    key.append(f"本机工具：which(python)={shutil.which('python') or '无'}　git={'有' if shutil.which('git') else '无'}")
    return R.ok(f"{platform.system()} {platform.release()} / {os.cpu_count()} 核 / Python {platform.python_version()}",
                key=key, data={"mem": mem, "disks": disks, "cpu": os.cpu_count(), "python": _python()})


def _disk_rows() -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    if _windows():
        try:
            import ctypes

            drives = []
            buffer = ctypes.create_unicode_buffer(4096)
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for index in range(26):
                if not (bitmask >> index) & 1:
                    continue
                root = f"{chr(65 + index)}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(root) in (2, 3, 4):  # 可移动/固定/网络
                    drives.append(root)
        except Exception:  # noqa: BLE001
            drives = [os.path.abspath(os.sep)]
    else:
        drives = ["/"]
    for root in drives[:12]:
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        rows.append((root, R.size(usage.total), R.size(usage.used), R.size(usage.free)))
    return rows


def _disk(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    rows = _disk_rows()
    if not rows:
        return R.fail("拿不到磁盘信息", next_="换 path 或用 sub=info")
    table = R.table(("盘", "总量", "已用", "可用"), rows, max_rows=12, max_col=16)
    return R.ok(f"{len(rows)} 个分区", key=table, data={"disks": rows})


def _mem(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    mem = _memory()
    if not mem:
        return R.fail("拿不到内存信息", next_="Windows/Linux 之外请用 sub=exec（free/vm_stat）")
    key = [
        f"总量：{R.size(mem['total'])}",
        f"可用：{R.size(mem['available'])}",
        f"占用：{mem['percent']}%",
    ]
    return R.ok(f"内存占用 {mem['percent']}%（{R.size(mem['available'])} 可用 / {R.size(mem['total'])} 总）",
                key=key, data=mem)


def _parse_size(text: str) -> int:
    """把 '12,345 K' / '1.2 GB' 解析成字节。"""
    cleaned = str(text or "").replace(",", " ").strip()
    match = re.match(r"^([\d.]+)\s*([KMG]B?)?", cleaned, re.IGNORECASE)
    if not match:
        return 0
    try:
        value = float(match.group(1))
    except ValueError:
        return 0
    unit = (match.group(2) or "B").upper()
    factor = {"B": 1, "K": 1024, "KB": 1024, "M": 1024**2, "MB": 1024**2,
              "G": 1024**3, "GB": 1024**3}.get(unit, 1)
    return int(value * factor)


def _proc(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    query = str(params.get("query") or params.get("name") or "").strip().lower()
    limit = safety.clamp_int(params.get("limit"), 15, minimum=1, maximum=MAX_ROWS)
    rows: list[tuple[str, str, str]] = []
    if _windows():
        result = proc.run(["tasklist", "/fo", "csv", "/nh"], timeout=15)
        if not result.get("ok") and not result.get("stdout"):
            return R.fail(f"tasklist 失败：{R.clip(result.get('stderr'), 120)}", next_="用 sub=exec 跑 Get-Process")
        import csv
        import io

        for row in csv.reader(io.StringIO(result.get("stdout") or "")):
            if len(row) < 5:
                continue
            name, pid, _session, _index, mem = row[:5]
            rows.append((name, pid, mem))
        key_index, value_index = 0, 2
    else:
        result = proc.run(["ps", "-eo", "comm=,pid=,rss="], timeout=15)
        for line in (result.get("stdout") or "").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            rows.append((parts[0], parts[1], parts[2]))
        key_index, value_index = 0, 2
    if query:
        rows = [row for row in rows if query in row[0].lower() or query == row[1]]
    rows.sort(key=lambda row: _parse_size(row[value_index]) if not _windows() else _parse_size(row[value_index]),
              reverse=True)
    shown = rows[:limit]
    table = R.table(("进程", "PID", "内存"), shown, max_rows=limit, max_col=28)
    return R.ok(f"{len(rows)} 个进程（显示 {len(shown)}，按内存排序）", key=table,
                data={"processes": [{"name": row[0], "pid": row[1], "mem": row[2]} for row in shown], "total": len(rows)})


def _port(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    want = str(params.get("port") or "").strip()
    limit = safety.clamp_int(params.get("limit"), 20, minimum=1, maximum=MAX_ROWS)
    result = proc.run(["netstat", "-ano"] if _windows() else ["ss", "-tulpn"], timeout=15)
    text = result.get("stdout") or ""
    if not text:
        result = proc.run(["netstat", "-tulpn"] if not _windows() else ["netstat", "-an"], timeout=15)
        text = result.get("stdout") or ""
    if not text:
        return R.fail("netstat/ss 没有输出", next_="用 sub=exec 跑 netstat -ano 看原始输出")
    rows: list[tuple[str, str, str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0].upper() not in ("TCP", "UDP", "tcp", "udp"):
            continue
        local = parts[1] if len(parts) > 1 else ""
        state = ""
        pid = ""
        if _windows():
            state = parts[3] if len(parts) > 3 else ""
            pid = parts[4] if len(parts) > 4 else ""
        else:
            state = parts[5] if len(parts) > 5 else "LISTEN"
            pid = parts[6].split("/")[0] if len(parts) > 6 else ""
        port = local.rsplit(":", 1)[-1]
        if want and want not in port:
            continue
        rows.append((port, local, state, pid))
    if not rows:
        return R.ok(f"没有匹配的监听端口（port={want or '全部'}）",
                   next_="确认服务是否启动；或放宽 port 参数", data={"rows": []})
    rows.sort(key=lambda row: row[0])
    table = R.table(("端口", "本地地址", "状态", "PID"), rows[:limit], max_rows=limit, max_col=30)
    return R.ok(f"{len(rows)} 条监听/连接记录", key=table, data={"rows": rows[:limit]})


def _env(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    prefix = str(params.get("prefix") or "").strip().lower()
    show_all = R.env_flag(params, "all")
    items = []
    for name, value in sorted(os.environ.items()):
        if prefix and not name.lower().startswith(prefix):
            continue
        items.append((name, safety.mask_value(name, value)))
    if not items:
        return R.ok("没有匹配的环境变量", next_="换成 prefix=PY 之类的前缀")
    limit = 40 if show_all else 20
    table = R.table(("变量", "值"), items[:limit], max_rows=limit, max_col=44)
    masked = sum(1 for _name, value in items if "***" in value)
    return R.ok(f"{len(items)} 个环境变量（{masked} 个密钥类已打码，显示前 {min(limit, len(items))}）",
                key=table, data={"count": len(items), "masked": masked,
                                 "variables": [{"name": name, "value": value} for name, value in items[:limit]]})


def _which(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    names = params.get("names") or params.get("name") or params.get("text") or task
    if isinstance(names, str):
        candidates = [item for item in re.split(r"[\s,，]+", names) if item]
    elif isinstance(names, list):
        candidates = [str(item) for item in names]
    else:
        candidates = []
    if not candidates:
        return R.fail("which 需要 names（数组或空格分隔）", next_='如 {"sub":"which","names":["python","git"]}')
    rows: list[tuple[str, str, str]] = []
    for name in candidates[:10]:
        path = shutil.which(name)
        version = ""
        if path:
            info = proc.versions([name, "--version"], timeout=8)
            version = R.clip(info.get("version") or "", 48)
        rows.append((name, path or "未安装", version))
    missing = [row[0] for row in rows if row[1] == "未安装"]
    table = R.table(("命令", "路径", "版本"), rows, max_rows=10, max_col=44)
    conclusion = f"{len(rows) - len(missing)}/{len(rows)} 个命令可用"
    if missing:
        return R.ok(conclusion + f"（缺 {', '.join(missing)}）", key=table,
                    next_="缺的命令可 pip/npm 装，或换等价工具", data={"rows": rows})
    return R.ok(conclusion, key=table, data={"rows": rows})


def _exec(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = params.get("argv")
    if isinstance(raw, list) and raw:
        argv = [str(item) for item in raw]
    elif isinstance(raw, str) and raw.strip():
        argv = _split_command(raw)
    else:
        text = str(params.get("text") or params.get("command") or task or "").strip()
        if not text:
            return R.fail("exec 需要 argv（数组，推荐）或 text（命令行字符串）",
                          next_='如 {"sub":"exec","argv":["python","-c","print(1)"]}')
        argv = _split_command(text)
    if not argv:
        return R.fail("命令为空", next_='如 {"argv":["python","--version"]}')
    timeout = safety.clamp_int(params.get("timeout"), int(DEFAULT_TIMEOUT), minimum=1,
                               maximum=int(proc.MAX_TIMEOUT))
    result = proc.run(argv, cwd=params.get("cwd"), timeout=timeout, params=params)
    if result.get("policy"):
        return R.fail(f"策略拒绝：{result['policy']}", next_="换白名单内的命令；确需执行传 allow_any=true 并自担风险",
                      key=[f"命令：{' '.join(argv[:6])}"])
    if result.get("timeout"):
        return R.fail(f"命令超时（{timeout}s）已终止", next_="缩短任务或加大 timeout（≤120s）",
                      key=[f"命令：{' '.join(argv[:6])}"])
    if result.get("error"):
        # 启动失败**不是**策略问题：要区分"程序不存在 / 不在 PATH"和"这是 shell 内建"，
        # 否则模型会把环境问题当成安全限制，反复换参数重试（第 37 轮实测）。
        hint = safety.builtin_hint(argv[0])
        next_line = hint or ("用 sub=which 确认命令是否安装/在 PATH 上；"
                             "或改用 python -c/-m 执行逻辑")
        return R.fail(f"命令没有启动起来：{result['error']}", next_=next_line,
                      key=[f"命令：{' '.join(argv[:6])}",
                           f"error_kind={result.get('error_kind') or 'spawn'}"],
                      data={"argv": argv, "error": result["error"],
                            "error_kind": result.get("error_kind", "")})
    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    code = result.get("code")
    out_lines = R.block(stdout, limit=max(3, min(12, budget // 40)), width=175)
    key = [f"exit={code}　耗时 {R.duration(result.get('elapsed_ms', 0))}　cwd={result.get('cwd', '')}"]
    if out_lines:
        key.append("stdout：")
        key.extend(out_lines)
    if stderr.strip():
        key.append("stderr：" + R.clip(stderr, 400))
    if result.get("truncated"):
        key.append("（输出已截断到 200KB）")
    ok = bool(result.get("ok"))
    conclusion = f"命令{'成功' if ok else '失败'}（exit={code}）"
    data = {"exit": code, "stdout": R.clip(stdout, 4000), "stderr": R.clip(stderr, 2000),
            "elapsed_ms": result.get("elapsed_ms"), "argv": argv}
    if ok:
        return R.ok(conclusion, key=key, data=data)
    return R.fail(conclusion, key=key, next_="看 stderr 定位；换参数或先 which 确认命令存在", data=data)


def _split_command(text: str) -> list[str]:
    """拆命令行（支持引号）：posix=False 保留 Windows 反斜杠路径。"""
    import shlex

    try:
        parts = shlex.split(str(text), posix=not _windows())
    except ValueError:
        parts = str(text).split()
    cleaned: list[str] = []
    for item in parts:
        if len(item) >= 2 and item[0] == item[-1] and item[0] in "\"'":
            item = item[1:-1]
        cleaned.append(item)
    return [item for item in cleaned if item != ""]


def _clip(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    op = str(params.get("op") or params.get("mode") or "read").strip().lower()
    if not _windows():
        return R.fail("clip 目前只支持 Windows（ctypes user32）", next_="macOS/Linux 可装 xclip 后用 sub=exec")
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except Exception as exc:  # noqa: BLE001
        return R.fail(f"加载 user32 失败：{exc}", next_="换用 sub=exec 的方案")
    # ⚠️ 64 位 Windows 上必须显式声明 argtypes/restype：ctypes 默认 restype 是 c_int(32 位)，
    # 会把 64 位句柄/指针截断成 32 位低半部，随后 wstring_at/memmove 直接 access violation
    # （实测：OSError: access violation reading 0x0000000006F39160）。
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    if op in ("write", "set", "copy"):
        text = str(params.get("text") or params.get("data") or "").strip()
        if not text:
            return R.fail("clip(write) 需要 text", next_='如 {"sub":"clip","op":"write","text":"要复制的内容"}')
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        if not user32.OpenClipboard(None):
            return R.fail("打不开剪贴板（可能被其它程序占用）", next_="稍后重试")
        try:
            user32.EmptyClipboard()
            data = ctypes.create_unicode_buffer(text)
            size = ctypes.sizeof(data)
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
            if not handle:
                return R.fail("GlobalAlloc 失败", next_="内容过大，分批复制")
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return R.fail("GlobalLock 失败（锁不到共享内存）", next_="稍后重试；或改用文件输出")
            ctypes.memmove(pointer, data, size)
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                return R.fail("SetClipboardData 失败", next_="重试或改用文件输出")
        finally:
            user32.CloseClipboard()
        return R.ok(f"已写入剪贴板（{len(text)} 字符）", key=[f"内容：{R.clip(text, 120)}"], data={"chars": len(text)})
    CF_UNICODETEXT = 13
    if not user32.OpenClipboard(None):
        return R.fail("打不开剪贴板（可能被其它程序占用）", next_="稍后重试")
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return R.ok("剪贴板为空（或不是文本）", data={"text": ""})
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return R.fail("GlobalLock 失败（剪贴板内容锁不到）", next_="稍后重试；或用 action=file 直接读文件")
        try:
            text = ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    return R.ok(f"剪贴板有 {len(text)} 字符", key=R.block(text, limit=8, width=170), data={"text": text})


_SUB = {
    "info": _info,
    "disk": _disk,
    "mem": _mem,
    "proc": _proc,
    "port": _port,
    "env": _env,
    "which": _which,
    "exec": _exec,
    "clip": _clip,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """sys 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"sys 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB))
    return handler(task, params or {}, budget)
