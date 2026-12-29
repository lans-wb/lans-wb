"""构建新鲜度：报告「当前进程里加载的代码」与「磁盘上的代码」是否一致。

为什么需要（真实踩坑，第 20 轮）：`mcp__dah__dah` 是被 DSH 拉起的**常驻 stdio MCP 服务**
（`python -m dah.toolgroup`），进程里的模块只 import 一次。改完源码后：
- 磁盘上是新逻辑；
- 进程里还是老逻辑；
- 工具照常返回 `ok=true`，**没有任何迹象表明你调用的是旧代码**。

这比报错更糟：改完 bug 的人以为修好了，实际调到的还是老版本，于是反复"修"同一个已修好的
问题。所以工具必须能自己说出「我加载的是哪一版、磁盘是不是比我新」。

## 第 30 轮修正：基线必须是「进程启动时刻」，不是「首次被调用的时刻」

第 20 版把基线记在模块 import 期。但本模块是**懒加载**的（`_act_capability` 里才
`from . import freshness`），于是基线变成了「第一次调 capability 那一刻磁盘上最新的 mtime」——
如果第一次调用发生在改完代码之后，`stale` 会**永远为 false**：假阴性。

更糟的是「检测器被自己的漂移吃掉」：报告漂移的代码本身在 `toolgroup.py` 里，
如果漂移的就是 `toolgroup.py`，那段代码在进程里**根本不存在**，于是连一行提示都不会有
（2026-11-24 实测：MCP 进程 19:24 启动，`dah/` 源码改到 01:18，`capability` 一言不发）。

修法两层：
1. `dah/__init__.py` 在**包导入期**记 `STARTED_AT`，并**主动 import 本模块**（不再懒加载），
   让基线 == 进程启动时刻；
2. 增加**源码指纹** `fp`：进程把自己的 fp 写进调用账本，外部脚本算出磁盘 fp 一比就知道
   有没有漂移——**不依赖被测进程的代码是否还活着**（这是纯 OS 事实，反过来也不会被漂移骗）。

判定口径（故意做得**保守**）：
- 只在**源码文件**（`dah/**/*.py`）的 mtime 比基线更新、或指纹不一致时才报 stale——
  不看数据/日志/测试（`data/`、`tests/` 改动不影响进程行为）；
- 结果缓存 `TTL` 秒：stat 一遍约 1ms，不值得每次调用都做，但也不能永远不查。

诚实边界：mtime 可能被检出/复制/时区搞乱（比如 git checkout 把旧文件 mtime 更新）。
所以这里报的是「**磁盘与进程加载的版本不一致**」这个事实，不是"你的改动一定生效了"；
反过来 stale=false 也不等于逻辑一定对。指纹只覆盖 `dah/**/*.py` 的相对路径+字节数+mtime，
不是内容哈希：改内容但字节数相同且 mtime 未变（碰不到正常情况下）时指纹不会变。
"""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path
from typing import Any

#: 源码根目录（dah/ 包所在的父目录不参与，只看包内 .py）
PACKAGE_ROOT = Path(__file__).resolve().parent

#: 新鲜度检查缓存秒数（stat 全包约 1ms，缓存避免每次调用都付）
TTL_SECONDS = 30

#: 指纹长度（够区分，又不占账本空间）
FP_LEN = 12


def _process_started() -> float:
    """进程启动时刻：优先用 `dah/__init__.py` 在包导入期记下的 `STARTED_AT`。"""
    package = sys.modules.get("dah")
    value = 0.0
    if package is not None:
        try:
            value = float(getattr(package, "STARTED_AT", 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
    # 兜底：本模块被单独 import（无 dah 包）时退回当前时刻，至少不会把基线算到未来
    return value or time.time()


#: 进程启动时刻（=「进程里这一版」的时间基线）
PROCESS_STARTED: float = _process_started()

#: 加载时刻的快照（`mtime` 是**基线**，不是"磁盘最新 mtime"；见模块 docstring）
_LOADED: dict[str, Any] = {}

#: 上次检查时间与结果
_last_checked: float = 0.0
_last_status: dict[str, Any] = {}


def _source_files(root: Path | None = None) -> list[Path]:
    """包内所有 .py（排除 __pycache__）。"""
    base = Path(root) if root is not None else PACKAGE_ROOT
    return [path for path in base.rglob("*.py") if "__pycache__" not in path.parts]


def _scan(root: Path | None = None) -> dict[str, Any]:
    """一次遍历同时算出快照与指纹（两次 rglob 会把包导入/检查成本翻倍）。"""
    base = Path(root) if root is not None else PACKAGE_ROOT
    newest_mtime = 0.0
    newest_file = ""
    count = 0
    rows: list[tuple[str, int, int, float]] = []
    for path in _source_files(base):
        try:
            info = path.stat()
        except OSError:
            continue
        count += 1
        stamp = info.st_mtime
        if stamp > newest_mtime:
            newest_mtime = stamp
            newest_file = path.name
        try:
            relative = path.relative_to(base).as_posix()
        except ValueError:  # pragma: no cover - rglob 结果必然在 base 下
            relative = path.as_posix()
        # int 用于指纹（稳定、可复算），float 用于「多少个文件比基线新」的精确比较
        rows.append((relative, int(info.st_size), int(stamp), stamp))
    digest = hashlib.sha1()
    for relative, size, int_mtime, _exact in sorted(rows, key=lambda row: row[0]):
        digest.update(f"{relative}\t{size}\t{int_mtime}\n".encode("utf-8"))
    return {
        "snapshot": {"mtime": newest_mtime, "file": newest_file, "count": count},
        "fingerprint": digest.hexdigest()[:FP_LEN],
        "rows": rows,
    }


def snapshot(root: Path | None = None) -> dict[str, Any]:
    """源码快照：最新 mtime、文件数、最新的那个文件。"""
    return _scan(root)["snapshot"]


def disk_fingerprint(root: Path | None = None) -> str:
    """磁盘源码指纹：全部 .py 的（相对路径, 字节数, mtime 秒）排序后 sha1 前 `FP_LEN` 位。

    `root` 只给测试用（可以在临时目录里造两个版本比指纹）；生产调用不传。
    """
    return str(_scan(root)["fingerprint"])


def loaded_fingerprint() -> str:
    """进程里这一版对应的指纹（import 期算一次，之后命中缓存）。"""
    value = _LOADED.get("fp")
    if not value:
        value = disk_fingerprint()
        _LOADED["fp"] = value
    return str(value)


def _stamp(mtime: float) -> str:
    """人类可读的时间戳（本地时区，秒级够用）。"""
    if not mtime:
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))


def _init() -> None:
    """import 期调用：记下「进程里这一版」的基线（由 `dah/__init__.py` 主动触发）。"""
    if _LOADED:
        return
    scanned = _scan()  # 一次扫描同时拿到快照与指纹（包导入期不该付两遍 rglob）
    disk_now = scanned["snapshot"]
    _LOADED.update({"file": disk_now["file"], "count": disk_now["count"]})
    # 关键：基线是**进程启动时刻**。任何在这个时刻之后被改过的源文件都可能是漂移，
    # 不管它"是不是最新那个"、也不管本模块被第几次调用才碰上。
    _LOADED["mtime"] = PROCESS_STARTED
    _LOADED["at"] = PROCESS_STARTED
    _LOADED["import_at"] = time.time()
    _LOADED["fp"] = scanned["fingerprint"]


_init()


def status(*, ttl: float = TTL_SECONDS, force: bool = False) -> dict[str, Any]:
    """当前是否「磁盘与进程加载的版本不一致」。

    返回 ``{"stale": bool, "loaded": {...}, "disk": {...}, "newer_count": int,
    "disk_fp": str, "fp_match": bool}``。
    """
    global _last_checked, _last_status
    now = time.time()
    if not force and _last_status and (now - _last_checked) < ttl:
        return _last_status
    scanned = _scan()
    disk = scanned["snapshot"]
    baseline = float(_LOADED.get("mtime") or 0.0)
    # 复用同一次扫描的 mtime（原来为了"数一下多少个文件更新"要再 stat 一遍全包）
    newer = sum(1 for _rel, _size, _int_mtime, exact in scanned["rows"]
                if exact > baseline + 1e-6)
    disk_fp = scanned["fingerprint"]
    loaded_fp = loaded_fingerprint()
    result = {
        # mtime 比基线新 → 改过；指纹不一致 → 内容/文件集合有变（含"mtime 没变但被替换"）
        "stale": bool(disk["mtime"] > baseline + 1e-6) or disk_fp != loaded_fp,
        "loaded": {"mtime": baseline, "at": _LOADED.get("at", 0.0), "fp": loaded_fp},
        "disk": disk,
        "disk_fp": disk_fp,
        "fp_match": bool(disk_fp == loaded_fp),
        "newer_count": newer,
    }
    _last_checked = now
    _last_status = result
    return result


def lines(*, force: bool = False) -> list[str]:
    """给 `capability`/`help` 用的一两行摘要（非 stale 时只说一句版本状态）。"""
    info = status(force=force)
    disk_fp = str(info.get("disk_fp") or "")
    if not info["stale"]:
        return [f"代码状态：进程与磁盘一致 fp={disk_fp}"
                f"（{info['disk'].get('count', 0)} 个源文件）"]
    loaded = info["loaded"]
    return [
        f"⚠ 代码比进程新：磁盘上有 {info['newer_count']} 个源文件在进程加载后被改过"
        f"（进程基线 {_stamp(loaded.get('at') or loaded.get('mtime'))}，磁盘最新 "
        f"{_stamp(info['disk'].get('mtime') or 0)} / {info['disk'].get('file', '')}；"
        f"fp 进程={loaded.get('fp')} 磁盘={disk_fp}）"
        "→ 当前运行的是**旧代码**，改过的逻辑尚未生效；重启 DSH（或该 MCP 服务）后才生效"
    ]
