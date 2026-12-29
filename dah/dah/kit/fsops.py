"""dah/kit/fsops.py — 文件系统家族：读/写/列/搜/复制/删除/打包（全部走安全门禁）。

契约：docs/KIT_CONTRACT.md §5.1（16 个子命令）。铁律：
- 纯标准库；import 期零 I/O；
- 读走 ``safety.resolve_read``，写走 ``safety.resolve_write``，删除一律 ``safety.trash``；
- 写盘统一 ``Path.write_text(..., encoding="utf-8")``（无 BOM），覆盖已有文件先做
  ``.bak-<时间戳>`` 备份；
- 内容型子命令只把少量关键行送进 key（``R.block``，≤24 行），完整内容放 data，
  并提示「加大 budget_tokens 或看 log 拿全文」；
- 失败一律 ``R.fail(具体原因, next_=怎么补)``，不抛异常、不 print。
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable, Sequence

from .. import paths as dah_paths
from . import result as R
from . import nlintake
from . import safety
from .spec import Spec, Sub

SPEC = Spec(
    name="file",
    subs=(
        Sub("read", "读文本文件（编码自适应/可分段）", "path, start?, lines?"),
        Sub("write", "写或覆盖文本（旧文件自动备份）", "path, content, overwrite?"),
        Sub("append", "追加文本（旧文件自动备份）", "path, content"),
        Sub("list", "列目录（文件名/大小/类型）", "path?, limit?"),
        Sub("tree", "目录结构（深度受限）", "path?, depth?"),
        Sub("glob", "按 glob 模式查找文件", "path?, pattern, depth?"),
        Sub("search", "在文件中搜文本/正则", "path?, query, pattern?, depth?"),
        Sub("stat", "文件信息（大小/时间/类型）", "path"),
        Sub("hash", "文件哈希", "path, algo?"),
        Sub("copy", "复制文件（目标已存在需覆盖）", "path, dest, overwrite?"),
        Sub("move", "移动文件（源进回收站）", "path, dest, overwrite?"),
        Sub("delete", "删除文件/目录（进回收站，需确认）", "path, confirm?"),
        Sub("mkdir", "创建目录（幂等）", "path"),
        Sub("replace", "批量文本替换（默认 dry-run）", "path?, old, new, dry_run?, confirm?"),
        Sub("zip", "打包文件/目录为 .zip", "path?, dest, overwrite?"),
        Sub("compare", "比较两个文本文件", "path, other"),
    ),
    when="文件读写/列目录/搜索/复制移动删除/打包",
    args="path?, content?, dest?, pattern?, query?, depth?",
    example='{"action":"file","params":{"sub":"read","path":"README.md","lines":40}}',
    keywords={
        "不一样": 2,
        "两个文件": 2,
        "比对": 2,
        "读文件": 3, "写文件": 3, "列目录": 3, "目录结构": 3, "文件列表": 3,
        "保存到": 3, "追加内容": 3, "复制文件": 3, "移动文件": 3, "重命名文件": 3,
        "删除文件": 3, "查找文件": 3, "找文件": 3, "文件信息": 3, "文件大小": 3,
        "批量替换": 3, "打包": 3, "压缩文件": 3, "文件路径": 2, "建目录": 2, "新建文件": 3,
        # 读文件的常见口语（否则「读一下 README.md」会被 report 的 readme 关键词抢走）
        # 注意：这里刻意用 2 而不是 3——"读一下 xxx.py" 这种带源码扩展名的请求应该归 code，
        # 权重过高会把代码文件读取全部抢到 file（v1.0 基准里被抓到过 1 例）。
        "读一下": 2, "前几行": 3, "开头几行": 3, ".md": 2,
    },
    module=__name__,
    cost="fast",
    safety=("fs:read", "fs:write", "fs:delete"),
)

#: 搜索/遍历时跳过的目录（避免把缓存/版本库当内容搜）。
_SKIP_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules",
    ".dah_backups", ".dah", "dist", "build", ".mypy_cache", ".ruff_cache",
}
_MAX_BATCH = 200


# ---------------------------------------------------------------------------
# 参数/路径/文本小工具
# ---------------------------------------------------------------------------
def _arg(params: dict[str, Any], *names: str, default: Any = None) -> Any:
    """按顺序取第一个非 None 参数（兼容 path/file、dest/to 等叫法）。"""

    for name in names:
        if name in params and params.get(name) is not None:
            return params[name]
    return default


def _text_arg(params: dict[str, Any], *names: str, default: str = "") -> str:
    value = _arg(params, *names, default=default)
    return "" if value is None else str(value)


def _flag(params: dict[str, Any], name: str, default: bool = False) -> bool:
    return R.env_flag(params, name, default)


def _line_limit(budget: int) -> int:
    """内容型 key 的显示行数：按预算缩放，保持在 6~24 行。"""

    try:
        value = int(budget or 0)
    except (TypeError, ValueError):
        value = 0
    return max(6, min(24, value // 45))


def _content_keys(text: str, budget: int) -> list[str]:
    """把正文变成少量 key 行（契约要求 width=180、行数随预算）。"""

    return R.block(text, limit=_line_limit(budget), width=180)


def _hint_full() -> str:
    return "加大 budget_tokens 或查看 log 里的 data 可拿全文"


def _read_dir(raw: Any, params: dict[str, Any]) -> tuple[Path | None, str]:
    """解析一个待读目录：相对路径按第一个允许根解析；拒绝敏感目录。"""

    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "缺少 path（要看哪个目录？）"
    target = Path(text)
    if not target.is_absolute():
        target = safety.roots(params)[0] / target
    try:
        resolved = target.expanduser().resolve()
    except OSError as exc:
        return None, f"路径解析失败：{exc}"
    if not resolved.exists():
        return None, f"目录不存在：{resolved}"
    if not resolved.is_dir():
        return None, f"不是目录：{resolved}"
    reason = safety.deny_reason(resolved)
    if reason:
        return None, reason
    return resolved, ""


def _inside_roots(path: Path, params: dict[str, Any]) -> bool:
    try:
        target = path.expanduser().resolve()
    except OSError:
        return False
    for root in safety.roots(params):
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _backup(path: Path) -> str:
    """覆盖写前做同目录 .bak-时间戳 备份；返回相对展示路径。"""

    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{index}")
        index += 1
    shutil.copy2(path, candidate)
    return R.rel(candidate)


def _write_utf8(path: Path, text: str) -> int:
    """UTF-8 无 BOM 写文本，**不做换行转换**（写什么就是什么）。

    第 42 轮修的 bug：原来用 `path.write_text(text, encoding="utf-8")`，而它的默认
    `newline=None` 会在 Windows 上把每个 `\\n` 翻成 `\\r\\n`；配合 `read_text` 读回时
    不归一化 `\\r\\n`，`append` 就变成「读回含 \\r 的文本 → 再翻一次」→ 每追加一次多一层
    `\\r`（`\\r\\n` → `\\r\\r\\n`），文件被逐步损坏。
    """
    payload = text.encode("utf-8")
    path.write_bytes(payload)
    return len(payload)


def _walk_files(root: Path, *, depth: int = 6, pattern: str = "*") -> list[Path]:
    """受限深度遍历文件（确定性排序、跳过缓存目录、上限 MAX_LIST_ENTRIES）。"""

    max_depth = max(1, min(6, int(depth or 6)))
    found: list[Path] = []
    root_depth = len(root.parts)
    try:
        for current, dirs, files in os.walk(root):
            current_path = Path(current)
            level = len(current_path.parts) - root_depth
            dirs[:] = sorted(item for item in dirs if item not in _SKIP_DIRS)
            if level >= max_depth:
                dirs[:] = []
            for name in sorted(files):
                candidate = current_path / name
                relative = candidate.relative_to(root).as_posix()
                if pattern and pattern not in ("*", "") and not (
                    fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(name, pattern)
                ):
                    continue
                found.append(candidate)
                if len(found) >= safety.MAX_LIST_ENTRIES:
                    return found
    except OSError:
        pass
    return found


def _file_mtime_iso(path: Path) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime))
    except OSError:
        return ""


def _fail_path(why: str, next_: str = "", **data: Any) -> dict[str, Any]:
    return R.fail(why, next_=next_ or "检查 path 是否在允许根内、文件是否存在", data=data)


# ---------------------------------------------------------------------------
# 各子命令
# ---------------------------------------------------------------------------
def _read(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = nlintake.path_or_task(params, task, "path", "file") or None
    path, why = safety.resolve_read(raw, params)
    if path is None:
        return _fail_path(why, '如 {"sub":"read","path":"README.md","lines":40}')
    text, encoding, truncated = R.read_text(path)
    safe_text, redacted = safety.redact(text)
    total_lines = len(text.splitlines())
    start = safety.clamp_int(_arg(params, "start", default=1), 1, minimum=1, maximum=max(1, total_lines))
    lines = safety.clamp_int(_arg(params, "lines", default=60), 60, minimum=1, maximum=400)
    selected = safe_text.splitlines()[start - 1:start - 1 + lines]
    shown = len(selected)
    keys = _content_keys("\n".join(selected), budget)
    conclusion = (
        f"读了 {R.rel(path)}（{len(text)} 字符, {encoding}）：共 {total_lines} 行，"
        f"本次显示第 {start}-{start + shown - 1 if shown else start - 1} 行（{shown} 行）；{_hint_full()}"
    )
    if truncated:
        conclusion += "；文件过大已截断读取"
    if redacted:
        conclusion += f"；脱敏 {redacted} 处"
    return R.ok(
        conclusion,
        key=keys,
        evidence=[f"path={R.rel(path)}", f"encoding={encoding}", f"total_lines={total_lines}"],
        next_="需要整份内容时加大 budget_tokens，或看 log 的 data.text",
        data={
            "path": str(path),
            "encoding": encoding,
            "total_lines": total_lines,
            "start": start,
            "shown": shown,
            "truncated": truncated,
            "redacted": redacted,
            "text": "\n".join(selected),
        },
    )


def _write(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = nlintake.path_or_task(params, task, "path", "file") or None
    if "content" not in params:
        return R.fail('缺少 content（要写什么？）', next_='如 {"sub":"write","path":"out.txt","content":"hello"}')
    content = str(params.get("content") or "")
    size = len(content.encode("utf-8"))
    if size > safety.MAX_WRITE_BYTES:
        return R.fail(
            f"content 过大（{R.size(size)} > {R.size(safety.MAX_WRITE_BYTES)}）",
            next_="拆分后分多次写，或用 append",
        )
    path, why = safety.resolve_write(raw, params)
    if path is None:
        return _fail_path(why, '写操作需在 CWD/DATA_DIR/params.workspace；如传 "workspace":"..."')
    existed = path.exists()
    if existed and not _flag(params, "overwrite", False):
        return R.fail(
            f"文件已存在：{R.rel(path)}（未传 overwrite=true）",
            next_='要覆盖请传 {"overwrite":true}；想保留旧内容用 append',
        )
    backup = _backup(path) if existed else ""
    written = _write_utf8(path, content)
    return R.ok(
        f"已写入 {R.rel(path)}（{R.size(written)}{'，旧文件已备份' if backup else '，新建文件'}）",
        key=[f"path={R.rel(path)}", f"bytes={written}", f"backup={backup or '无'}"],
        next_='用 {"sub":"read","path":"..."} 复核内容',
        data={"path": str(path), "bytes": written, "created": not existed, "backup": backup},
    )


def _append(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = nlintake.path_or_task(params, task, "path", "file") or None
    if "content" not in params:
        return R.fail("缺少 content（要追加什么？）", next_='如 {"sub":"append","path":"log.txt","content":"..."}')
    content = str(params.get("content") or "")
    path, why = safety.resolve_write(raw, params)
    if path is None:
        return _fail_path(why)
    existed = path.exists()
    backup = ""
    old_text = ""
    encoding = "utf-8"
    if existed:
        old_text, encoding, _trunc = R.read_text(path)
        backup = _backup(path)
    # 追加必须**保留原文件编码与换行**：旧实现无条件 UTF-8 写回，于是 GBK 文件追加后
    # 被静默转成 UTF-8（第 42 轮实测），下游按 GBK 读会直接报错。
    merged = old_text + content
    try:
        payload = merged.encode(encoding or "utf-8")
    except (LookupError, UnicodeEncodeError):
        payload = merged.encode("utf-8")
        encoding = "utf-8"
    path.write_bytes(payload)
    written = len(payload)
    return R.ok(
        f"已追加到 {R.rel(path)}（+{R.size(len(content.encode('utf-8')))}，总计 {R.size(written)}）",
        key=[f"path={R.rel(path)}", f"backup={backup or '无'}", f"encoding={encoding}"],
        next_="用 read 复核；写前已备份原文件（若存在）",
        data={"path": str(path), "backup": backup, "bytes": written, "encoding": encoding},
    )


def _list(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = _arg(params, "path", "dir", default=".")
    root, why = _read_dir(raw, params)
    if root is None:
        return _fail_path(why, '如 {"sub":"list","path":"."}')
    limit = safety.clamp_int(_arg(params, "limit", default=30), 30, minimum=1, maximum=200)
    try:
        entries = sorted(root.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except OSError as exc:
        return R.fail(f"读目录失败：{exc}", next_="检查目录权限")
    total = len(entries)
    shown_entries, omitted = R.truncate_list(entries, limit)
    rows = []
    for item in shown_entries:
        try:
            size_text = "DIR" if item.is_dir() else R.size(item.stat().st_size)
        except OSError:
            size_text = "?"
        rows.append([item.name, "目录" if item.is_dir() else "文件", size_text, _file_mtime_iso(item)])
    keys = R.table(["名称", "类型", "大小", "修改时间"], rows, max_rows=30, max_col=30)
    if omitted:
        keys.append(f"…另有 {omitted} 项（加大 limit 或看 log）")
    return R.ok(
        f"列出 {R.rel(root)}：共 {total} 项，本次显示 {len(shown_entries)} 项",
        key=keys,
        evidence=[f"dir={R.rel(root)}", f"total={total}"],
        next_="用 tree 看层级、glob 按模式查找",
        data={"dir": str(root), "total": total, "entries": [item.name for item in shown_entries]},
    )


def _tree(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = _arg(params, "path", "dir", default=".")
    root, why = _read_dir(raw, params)
    if root is None:
        return _fail_path(why)
    depth = safety.clamp_int(_arg(params, "depth", default=2), 2, minimum=1, maximum=6)
    files = _walk_files(root, depth=depth)
    rels = [item.relative_to(root).as_posix() for item in files]
    total = len(rels)
    shown, omitted = R.truncate_list(rels, max(8, min(20, _line_limit(budget) * 2)))
    keys = R.tree(shown, limit=len(shown))
    if omitted:
        keys.append(f"…另有 {omitted} 个文件（加大 depth 或看 log）")
    return R.ok(
        f"目录结构 {R.rel(root)}：{total} 个文件（depth≤{depth}）",
        key=keys,
        next_="用 glob 精确过滤，或用 read 看具体文件",
        data={"root": str(root), "depth": depth, "files": rels[:200]},
    )


def _glob(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = _arg(params, "path", "dir", default=".")
    pattern = _text_arg(params, "pattern", "glob", "query", default="")
    if not pattern:
        return R.fail("缺少 pattern（如 *.py）", next_='如 {"sub":"glob","path":".","pattern":"*.py"}')
    root, why = _read_dir(raw, params)
    if root is None:
        return _fail_path(why)
    depth = safety.clamp_int(_arg(params, "depth", default=6), 6, minimum=1, maximum=6)
    matches = [item.relative_to(root).as_posix() for item in _walk_files(root, depth=depth, pattern=pattern)]
    total = len(matches)
    shown, omitted = R.truncate_list(matches, _line_limit(budget))
    keys = [f"· {item}" for item in shown]
    if omitted:
        keys.append(f"…另有 {omitted} 个命中（加大 budget/limit 或看 log）")
    return R.ok(
        f"glob {pattern!r} 在 {R.rel(root)} 命中 {total} 个文件，本次显示 {len(shown)} 个",
        key=keys,
        next_="用 read/search 看内容，或加大 depth 查更深目录",
        data={"root": str(root), "pattern": pattern, "matches": matches[:500], "total": total},
    )


def _search(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    query = _text_arg(params, "query", "keyword", "text", default="")
    if not query:
        return R.fail("缺少 query（要搜什么文本？）", next_='如 {"sub":"search","path":".","query":"TODO"}')
    raw = _arg(params, "path", "dir", default=".")
    pattern = _text_arg(params, "pattern", "glob", default="*") or "*"
    regex = _flag(params, "regex", False)
    ignore_case = _flag(params, "ignore_case", True)
    depth = safety.clamp_int(_arg(params, "depth", default=6), 6, minimum=1, maximum=6)
    root = Path(raw)
    base = safety.roots(params)[0] if not root.is_absolute() else root
    files: list[Path]
    if base.is_file():
        files = [base]
        root_for_rel = base.parent
    else:
        directory, why = _read_dir(raw, params)
        if directory is None:
            return _fail_path(why, '如 {"sub":"search","path":".","query":"TODO"}')
        files = _walk_files(directory, depth=depth, pattern=pattern)
        root_for_rel = directory
    try:
        compiled = re.compile(query if regex else re.escape(query), re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return R.fail(f"正则/查询非法：{exc}", next_="修正 pattern；要按字面搜索去掉 regex=true")
    hits: list[tuple[str, int, str]] = []
    scanned = 0
    for item in files:
        try:
            if item.stat().st_size > safety.MAX_READ_BYTES:
                continue
            raw_bytes = item.read_bytes()
        except OSError:
            continue
        if R.is_binary(raw_bytes):
            continue
        scanned += 1
        text, _encoding, _truncated = R.read_text(item)
        for line_no, line in enumerate(text.splitlines(), start=1):
            if compiled.search(line):
                hits.append((item.relative_to(root_for_rel).as_posix(), line_no, line.strip()[:180]))
                if len(hits) >= safety.MAX_LIST_ENTRIES:
                    break
        if len(hits) >= safety.MAX_LIST_ENTRIES:
            break
    total = len(hits)
    shown, omitted = R.truncate_list(hits, _line_limit(budget))
    keys = [R.clip(f"{path}:{line_no}: {text}", 180) for path, line_no, text in shown]
    if omitted:
        keys.append(f"…另有 {omitted} 处命中（加大 budget_tokens 或看 log.data.hits）")
    conclusion = (
        f"在 {scanned} 个文件中命中 {total} 处，本次显示前 {len(shown)} 处；{_hint_full()}"
    )
    return R.ok(
        conclusion,
        key=keys,
        evidence=[f"query={query}", f"pattern={pattern}", f"scanned_files={scanned}"],
        next_="用 regex=true 支持正则；加大 depth/limit 扩大范围",
        data={"query": query, "total": total, "scanned": scanned, "hits": hits[:200]},
    )


def _stat(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = nlintake.path_or_task(params, task, "path", "file") or None
    path, why = safety.resolve_read(raw, params)
    if path is None:
        return _fail_path(why, '如 {"sub":"stat","path":"README.md"}')
    try:
        info = path.stat()
        sample = path.read_bytes()[:4096]
    except OSError as exc:
        return R.fail(f"读取文件信息失败：{exc}", next_="检查文件权限/是否存在")
    text, encoding, _truncated = R.read_text(path) if info.st_size <= safety.MAX_READ_BYTES else ("", "binary", True)
    return R.ok(
        f"{R.rel(path)}：{R.size(info.st_size)}，{_file_mtime_iso(path)}，{'二进制' if R.is_binary(sample) else '文本'}",
        key=[
            f"path={R.rel(path)}",
            f"size={info.st_size} bytes（{R.size(info.st_size)}）",
            f"mtime={_file_mtime_iso(path)}",
            f"type={'二进制' if R.is_binary(sample) else '文本'}",
            f"lines={len(text.splitlines())}",
        ],
        evidence=[f"encoding={encoding}", f"mode={oct(info.st_mode)}"],
        next_="用 read 看内容，或 hash 记录指纹",
        data={"path": str(path), "size": info.st_size, "mtime": _file_mtime_iso(path), "binary": R.is_binary(sample)},
    )


def _hash(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = nlintake.path_or_task(params, task, "path", "file") or None
    path, why = safety.resolve_read(raw, params)
    if path is None:
        return _fail_path(why)
    algo = _text_arg(params, "algo", "algorithm", default="sha256").lower()
    if algo not in {"md5", "sha1", "sha256", "sha512"}:
        return R.fail(f"不支持的算法：{algo}", next_="algo 用 md5/sha1/sha256/sha512")
    try:
        digest = hashlib.new(algo)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        return R.fail(f"读取失败：{exc}", next_="检查文件权限")
    value = digest.hexdigest()
    return R.ok(
        f"{R.rel(path)} 的 {algo} = {value}",
        key=[f"path={R.rel(path)}", f"{algo}={value}", f"size={R.size(path.stat().st_size)}"],
        next_="需要多种算法时分开调用，或看 log.data",
        data={"path": str(path), "algo": algo, "hash": value, "size": path.stat().st_size},
    )


def _copy(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    src = _arg(params, "path", "source", "src", default=None) or (task.strip() if task.strip() else None)
    dest = _arg(params, "dest", "target", "to", default=None)
    if dest is None:
        return R.fail("缺少 dest（复制到哪？）", next_='如 {"sub":"copy","path":"a.txt","dest":"b.txt"}')
    # 目录要**单独说清**：`resolve_read` 会回「这是目录不是文件（列表用 sub=list）」，
    # 而 copy 的真实限制是"只复制文件"，通用 next_"检查是否存在"会把人带偏（第 42 轮实测）。
    raw_src = Path(str(src)) if src else None
    if raw_src is not None and raw_src.exists() and raw_src.is_dir():
        return R.fail(
            f"copy 只复制**文件**，不复制目录：{R.rel(raw_src) if raw_src.is_absolute() else raw_src.name}",
            next_='要搬目录内容：用 sub=zip 打包（解包用 action=decode），或 sub=list + 逐个 copy 文件',
        )
    source, why = safety.resolve_read(src, params)
    if source is None:
        return _fail_path(why)
    dest_path = Path(str(dest))
    if dest_path.exists() and dest_path.is_dir():
        dest = str(dest_path / source.name)
    target, why = safety.resolve_write(dest, params)
    if target is None:
        return _fail_path(why, "目标必须在 CWD/DATA_DIR/params.workspace 内")
    if target.exists() and not _flag(params, "overwrite", False):
        return R.fail(f"目标已存在：{R.rel(target)}", next_='传 overwrite=true 覆盖（会先备份）')
    backup = _backup(target) if target.exists() else ""
    try:
        shutil.copy2(source, target)
    except OSError as exc:
        return R.fail(f"复制失败：{exc}", next_="检查读写权限/磁盘空间")
    return R.ok(
        f"已复制 {R.rel(source)} → {R.rel(target)}（{R.size(target.stat().st_size)}）",
        key=[f"source={R.rel(source)}", f"dest={R.rel(target)}", f"backup={backup or '无'}"],
        next_="用 read/stat 复核目标",
        data={"source": str(source), "dest": str(target), "backup": backup},
    )


def _move(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    src = _arg(params, "path", "source", "src", default=None) or (task.strip() if task.strip() else None)
    dest = _arg(params, "dest", "target", "to", default=None)
    if dest is None:
        return R.fail("缺少 dest（移动到哪？）", next_='如 {"sub":"move","path":"a.txt","dest":"b.txt"}')
    raw_src = Path(str(src)) if src else None
    if raw_src is not None and raw_src.exists() and raw_src.is_dir():
        return R.fail(
            f"move 只移动**文件**，不移动目录：{raw_src.name}",
            next_='要搬目录内容：用 sub=zip 打包（解包用 action=decode），或 sub=list + 逐个 move 文件',
        )
    source, why = safety.resolve_read(src, params)
    if source is None:
        return _fail_path(why)
    dest_path = Path(str(dest))
    if dest_path.exists() and dest_path.is_dir():
        dest = str(dest_path / source.name)
    target, why = safety.resolve_write(dest, params)
    if target is None:
        return _fail_path(why)
    if target.exists() and not _flag(params, "overwrite", False):
        return R.fail(f"目标已存在：{R.rel(target)}", next_='传 overwrite=true 覆盖（会先备份）')
    backup = _backup(target) if target.exists() else ""
    try:
        shutil.copy2(source, target)
        trashed = safety.trash(source)
    except OSError as exc:
        return R.fail(f"移动失败：{exc}", next_="检查读写权限；源文件是否已被占用")
    return R.ok(
        f"已移动 {R.rel(source)} → {R.rel(target)}（源进回收站：{R.rel(trashed)}）",
        key=[f"dest={R.rel(target)}", f"trash={R.rel(trashed)}", f"backup={backup or '无'}"],
        next_="用 read/stat 复核目标；源文件可从回收站恢复",
        data={"source": str(source), "dest": str(target), "trash": str(trashed)},
    )


def _delete(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    if not _flag(params, "confirm", False):
        return R.fail("删除需要 confirm=true（这是不可逆操作的安全闸）", next_='确认后传 {"confirm":true}')
    raw = _arg(params, "path", "file", "dir", default=None) or (task.strip() if task.strip() else None)
    pattern = _text_arg(params, "pattern", "glob", default="")
    targets: list[Path] = []
    if pattern:
        directory, why = _read_dir(raw, params)
        if directory is None:
            return _fail_path(why)
        targets = _walk_files(directory, depth=6, pattern=pattern)
    else:
        if not raw:
            return R.fail("缺少 path（要删什么？）", next_="传 path 或 pattern")
        candidate = Path(str(raw))
        if not candidate.is_absolute():
            candidate = safety.roots(params)[0] / candidate
        try:
            candidate = candidate.expanduser().resolve()
        except OSError as exc:
            return R.fail(f"路径解析失败：{exc}", next_="检查 path")
        if not candidate.exists():
            return R.fail(f"不存在：{candidate}", next_="确认 path 是否正确")
        if not _inside_roots(candidate, params):
            return R.fail(f"拒绝删除允许根之外：{candidate}", next_="文件删除限制在 CWD/DATA_DIR/params.workspace")
        targets = [candidate]
    if len(targets) > _MAX_BATCH:
        return R.fail(
            f"一次最多删除 {_MAX_BATCH} 个，本次匹配 {len(targets)} 个",
            next_="缩小 pattern 后分批删除",
        )
    moved: list[str] = []
    errors: list[str] = []
    for item in targets:
        try:
            moved.append(R.rel(safety.trash(item)))
        except OSError as exc:
            errors.append(f"{R.rel(item)}: {exc}")
    if errors:
        return R.fail(
            f"删除完成 {len(moved)} 个，失败 {len(errors)} 个", next_="检查失败项权限/占用",
            key=[f"失败：{item}" for item in errors[:6]], data={"moved": moved, "errors": errors},
        )
    return R.ok(
        f"已删除 {len(moved)} 项（进回收站 DATA_DIR/trash）",
        key=[f"· {item}" for item in moved[:12]],
        next_="回收站保留原文件，可手动恢复",
        data={"moved": moved, "trash_dir": str(dah_paths.DATA_DIR / "trash")},
    )


def _mkdir(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = _arg(params, "path", "dir", default=None) or (task.strip() if task.strip() else None)
    if not raw:
        return R.fail("缺少 path（要建哪个目录？）", next_='如 {"sub":"mkdir","path":"new_dir"}')
    target = Path(str(raw))
    if not target.is_absolute():
        target = safety.roots(params)[0] / target
    try:
        target = target.expanduser().resolve()
    except OSError as exc:
        return R.fail(f"路径解析失败：{exc}", next_="检查 path")
    if target.exists() and target.is_dir():
        return R.ok(f"目录已存在：{R.rel(target)}（幂等）", key=[f"path={R.rel(target)}"], data={"path": str(target)})
    path, why = safety.resolve_write(str(raw), params)
    if path is None:
        return _fail_path(why)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return R.fail(f"创建目录失败：{exc}", next_="检查父目录权限")
    return R.ok(f"已创建目录 {R.rel(path)}", key=[f"path={R.rel(path)}"], data={"path": str(path)})


def _replace(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    raw = _arg(params, "path", "file", "dir", default=".") or "."
    old = _text_arg(params, "old", "find", "query", "anchor", default="")
    new = _text_arg(params, "new", "replacement", "replace", default="")
    if not old:
        return R.fail("缺少 old（要替换什么？）", next_='如 {"sub":"replace","path":"a.txt","old":"x","new":"y"}')
    dry_run = _flag(params, "dry_run", True)
    if not dry_run and not _flag(params, "confirm", False):
        return R.fail("真正落盘需要 dry_run=false 且 confirm=true", next_='先 dry-run 看将改多少处，再传 {"dry_run":false,"confirm":true}')
    regex = _flag(params, "regex", False)
    base = Path(str(raw))
    if not base.is_absolute():
        base = safety.roots(params)[0] / base
    try:
        base = base.expanduser().resolve()
    except OSError as exc:
        return R.fail(f"路径解析失败：{exc}", next_="检查 path")
    if not base.exists():
        return R.fail(f"不存在：{base}", next_="确认 path")
    files = [base] if base.is_file() else _walk_files(base, depth=6)
    if len(files) > _MAX_BATCH:
        return R.fail(f"一次最多替换 {_MAX_BATCH} 个文件，本次 {len(files)} 个", next_="缩小目录/pattern 后分批")
    try:
        compiled = re.compile(old if regex else re.escape(old))
    except re.error as exc:
        return R.fail(f"正则非法：{exc}", next_="修正 old 或去掉 regex=true")
    planned: list[str] = []
    changed = 0
    total_replacements = 0
    errors: list[str] = []
    for item in files:
        try:
            if item.stat().st_size > safety.MAX_READ_BYTES:
                continue
            text, _encoding, _trunc = R.read_text(item)
        except OSError:
            continue
        count = len(compiled.findall(text))
        if not count:
            continue
        total_replacements += count
        relative = R.rel(item)
        planned.append(f"{relative}: {count} 处")
        if not dry_run:
            backup = _backup(item)
            _write_utf8(item, compiled.sub(new, text))
            changed += 1
            planned[-1] += f"（已改，备份 {backup}）"
        if len(planned) >= 15:
            break
    mode = "计划（dry-run，未落盘）" if dry_run else "已落盘"
    conclusion = (
        f"批量替换 {old!r} → {new!r}：{len(planned)} 个文件 / {total_replacements} 处，{mode}"
    )
    if dry_run:
        conclusion += "；真正修改需 dry_run=false + confirm=true"
    if errors:
        conclusion += f"；失败 {len(errors)} 个"
    return R.ok(
        conclusion,
        key=planned[: _line_limit(budget)],
        next_='确认后传 {"dry_run":false,"confirm":true}；落盘前会 .bak 备份',
        data={"dry_run": dry_run, "files": planned, "total_replacements": total_replacements, "changed": changed, "errors": errors},
    )


def _zip(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    dest_raw = _arg(params, "dest", "target", "to", default=None)
    if dest_raw is None:
        return R.fail("缺少 dest（打包输出路径？）", next_='如 {"sub":"zip","path":"src","dest":"out.zip"}')
    dest, why = safety.resolve_write(dest_raw, params)
    if dest is None:
        return _fail_path(why)
    if dest.suffix.lower() != ".zip":
        return R.fail("dest 必须是 .zip 文件", next_='如 {"dest":"bundle.zip"}')
    raw_paths = _arg(params, "paths", default=None)
    sources: list[Path] = []
    if isinstance(raw_paths, Sequence) and not isinstance(raw_paths, (str, bytes)):
        for item in raw_paths:
            source, why = safety.resolve_read(item, params)
            if source is None:
                return _fail_path(why)
            sources.append(source)
    else:
        raw = _arg(params, "path", "file", "dir", default=None) or (task.strip() if task.strip() else None)
        source, why = safety.resolve_read(raw, params)
        if source is not None:
            sources.append(source)
        else:
            directory, dir_why = _read_dir(raw, params)
            if directory is None:
                return _fail_path(why or dir_why)
            sources = _walk_files(directory, depth=6)
    if len(sources) > _MAX_BATCH:
        return R.fail(f"一次最多打包 {_MAX_BATCH} 个文件，本次 {len(sources)} 个", next_="缩小目录后分批")
    backup = _backup(dest) if dest.exists() else ""
    if dest.exists() and not _flag(params, "overwrite", True):
        return R.fail(f"目标已存在：{R.rel(dest)}", next_="传 overwrite=true（会先备份）")
    try:
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for item in sources:
                if item.is_dir():
                    continue
                archive.write(item, arcname=item.name if len(sources) == 1 else item.name)
    except OSError as exc:
        return R.fail(f"打包失败：{exc}", next_="检查目标目录权限/磁盘空间")
    return R.ok(
        f"已打包 {len(sources)} 个文件到 {R.rel(dest)}（{R.size(dest.stat().st_size)}）",
        key=[f"dest={R.rel(dest)}", f"files={len(sources)}", f"backup={backup or '无'}"],
        next_="需要解包时用 decode 家族（file 不做 unzip）",
        data={"dest": str(dest), "files": [R.rel(item) for item in sources], "backup": backup},
    )


def _compare(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    first_raw = nlintake.path_or_task(params, task, "path", "file") or None
    second_raw = _arg(params, "other", "dest", "path2", "file2", default=None)
    if second_raw is None:
        return R.fail("缺少 other（第二个文件路径）", next_='如 {"sub":"compare","path":"a.txt","other":"b.txt"}')
    first, why = safety.resolve_read(first_raw, params)
    if first is None:
        return _fail_path(why)
    second, why = safety.resolve_read(second_raw, params)
    if second is None:
        return _fail_path(why)
    left, left_encoding, _ = R.read_text(first)
    right, right_encoding, _ = R.read_text(second)
    diff = list(
        difflib.unified_diff(
            left.splitlines(),
            right.splitlines(),
            fromfile=R.rel(first),
            tofile=R.rel(second),
            lineterm="",
        )
    )
    changed = sum(1 for line in diff if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))
    keys = _content_keys("\n".join(diff[:200]), budget)
    return R.ok(
        f"比较 {R.rel(first)} ↔ {R.rel(second)}：差异 {changed} 行，本次显示 {min(len(keys), _line_limit(budget))} 行；{_hint_full()}",
        key=keys,
        evidence=[f"left={left_encoding}", f"right={right_encoding}"],
        next_="需要完整 diff 看 log.data.diff",
        data={"left": str(first), "right": str(second), "changed_lines": changed, "diff": diff[:800]},
    )


_SUB = {
    "read": _read,
    "write": _write,
    "append": _append,
    "list": _list,
    "tree": _tree,
    "glob": _glob,
    "search": _search,
    "stat": _stat,
    "hash": _hash,
    "copy": _copy,
    "move": _move,
    "delete": _delete,
    "mkdir": _mkdir,
    "replace": _replace,
    "zip": _zip,
    "compare": _compare,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """家族入口：sub → handler；未知 sub / 内部异常都降级成诚实失败。"""

    handler = _SUB.get(str(sub or "").strip().lower())
    if handler is None:
        return R.fail(
            f"file 不支持子命令 {sub!r}",
            next_="用 dah_help query=file 看 16 个子命令",
            data={"subs": list(_SUB)},
        )
    try:
        return handler(task or "", params or {}, int(budget or 0))
    except Exception as exc:  # noqa: BLE001 - 家族层兜底，不炸协议层
        return R.fail(
            f"file({sub}) 内部异常 {type(exc).__name__}: {str(exc)[:160]}",
            next_="换参数重试；持续失败发消息给 lead",
        )
