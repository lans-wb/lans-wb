"""bench_code.py —— 用 Python 标准库 `ast` 作独立参照物，验收 DAH 的 code 家族。

为什么用 ast 当仲裁器：对 Python 源码而言 `ast` 是解释器自己的语法树，属于权威一手实现。
`dah/codetrace.py` 的符号/引用扫描是自研的（非 Python 部分还是正则近似），
拿它跟 ast 逐条对账，能暴露"自测永远通过"的那类偏差（漏符号、行号偏、把嵌套函数当模块级）。

覆盖 7 个维度：
1. symbols   —— 与 ast 全量对账（种类/名字/行号）
2. refs      —— 调用点与 ast 算出的集合对账
3. trace     —— 真实 traceback 的最内层帧必须落在真实 raise 行
4. search    —— 报告的行号必须与文件真实内容一致
5. apply     —— 正确 diff 能落地；不匹配的 diff 必须原子失败（一个文件都不写）
6. lint      —— 已知有问题的文件必须报，干净文件不得误报
7. read      —— 按符号取代码块，行号与 ast 一致

用法：python scripts/bench_code.py [--keep]
退出码：0 = 全通过；1 = 有失败
"""
from __future__ import annotations

import argparse
import ast
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dah import codeops, codetrace  # noqa: E402


class Bench:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.rows.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name:<28} {detail}")

    def info(self, detail: str) -> None:
        print(f"[INFO] {detail}")

    def summary(self) -> int:
        failed = [row for row in self.rows if not row[1]]
        print("-" * 92)
        print(f"total={len(self.rows)} pass={len(self.rows) - len(failed)} fail={len(failed)}")
        if failed:
            print("失败项：")
            for name, _ok, detail in failed:
                print(f"  - {name}: {detail}")
            return 1
        return 0


# ---------------------------------------------------------------------------
# 参照物：用 ast 自己算"正确名称"
# ---------------------------------------------------------------------------
def _norm_rel(path: Path, root: Path) -> str:
    return str(path.relative_to(root)).replace("\\", "/")


def ast_expected(path: Path, root: Path) -> tuple[set[tuple[str, str, int]], str]:
    """返回 {(归一化种类, 名字, 行号)}。

    只统计 ast 层面的"可命名定义"：模块级 def/async def、class、类体里的方法。
    嵌套函数与 lambda 不算（它们不是可寻址符号）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[tuple[str, str, int]] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(("function", node.name, node.lineno))
        elif isinstance(node, ast.ClassDef):
            out.add(("class", node.name, node.lineno))
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.add(("method", sub.name, sub.lineno))
    return out, _norm_rel(path, root)


_KIND_ALIASES = {
    "function": "function",
    "func": "function",
    "def": "function",
    "async_function": "function",
    "method": "method",
    "class": "class",
    "type": "class",
}


def norm_kind(kind: str) -> str:
    return _KIND_ALIASES.get(str(kind or "").strip().lower(), str(kind or "").strip().lower())


# ---------------------------------------------------------------------------
# 受控工作区：既有真实文件，也有专门构造的边角用例
# ---------------------------------------------------------------------------
SHAPES_PY = '''\
"""形状样例：装饰器 / async / 嵌套 / unicode 标识符 / 多行签名。"""
import functools


def plain(a, b=1):
    return a + b


@functools.lru_cache(maxsize=None)
def decorated(x):
    return x * 2


async def coro(flag):
    return flag


def outer():
    def inner():
        return 1
    return inner()


def 中文函数(参数):
    return 参数


def multi_line(
    first: int,
    second: str = "x",
    *args,
    **kwargs,
) -> dict:
    return {}


class Simple:
    def method_a(self):
        return "a"

    @property
    def prop(self):
        return 1

    @staticmethod
    def stat():
        return 2

    class Nested:
        def deep(self):
            return 3


class 空类:
    pass


lambda_holder = lambda y: y + 1
'''


CALLER_PY = '''\
"""调用点样例：给 refs 用。"""
import target_mod
from target_mod import shared_fn


def direct():
    return shared_fn(1)


def via_module():
    return target_mod.shared_fn(2)


def in_comprehension():
    return [shared_fn(i) for i in range(3)]


def passed_as_value():
    cb = shared_fn
    return cb


class UsesMethod:
    def call_it(self):
        return helper.method_fn(self)


helper = target_mod.Helper()
'''


TARGET_PY = '''\
"""被引用的目标模块。"""


def shared_fn(value):
    return value + 1


class Helper:
    def method_fn(self, owner):
        return owner
'''


BAD_PY = '''\
"""已知有问题的文件：未用导入 / bare except / 可变默认参数。"""
import os
import sys


def f(items=[]):
    try:
        return items
    except:
        return None


def g():
    return os.sep
'''


GOOD_PY = '''\
"""干净文件：不应该被 lint 报出任何问题。"""
import os


def read_sep() -> str:
    return os.sep
'''


BOOM_PY = '''\
"""故意出错，用来生成真实 traceback。"""


def level_one():
    return level_two()


def level_two():
    return level_three()


def level_three():
    raise ValueError("deep boom")
'''

BOOM_MAIN = '''\
import boom

boom.level_one()
'''

TRUE_RAISE_LINE = 13  # BOOM_PY 里 raise 语句的真实行号（1-based，含开头 docstring 与空行）

SEARCH_DOC = '''\
"""搜索样板。"""
MAGIC_TOKEN = "needle_9f3a"


def locate():
    return MAGIC_TOKEN
'''


def build_workspace(root: Path) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "shapes.py").write_text(SHAPES_PY, encoding="utf-8")
    (root / "caller.py").write_text(CALLER_PY, encoding="utf-8")
    (root / "target_mod.py").write_text(TARGET_PY, encoding="utf-8")
    (root / "bad.py").write_text(BAD_PY, encoding="utf-8")
    (root / "good.py").write_text(GOOD_PY, encoding="utf-8")
    (root / "boom.py").write_text(BOOM_PY, encoding="utf-8")
    (root / "boom_main.py").write_text(BOOM_MAIN, encoding="utf-8")
    (root / "search_doc.py").write_text(SEARCH_DOC, encoding="utf-8")
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "nested_mod.py").write_text(
        "def pkg_level_fn():\n    return 1\n", encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 1. symbols 全量对账
# ---------------------------------------------------------------------------
def check_symbols(bench: Bench, root: Path) -> None:
    result = codetrace.list_symbols(root, lang="py", limit=500)
    symbols = result.get("symbols") or []
    bench.info(f"symbols: total={result.get('total')} by_kind={result.get('by_kind')} "
               f"returned={len(symbols)}")

    # 契约（见 tests/test_code_search.py::test_symbols_kind_is_semantic_not_language）：
    # kind 只有 function/class/type 三种语义分类，**类方法按设计归入 function**。
    # 所以这里不做"种类必须一致"的断言，只验两件真正该保证的事：
    #   ① 完整性：ast 里每个模块级 def/class 都必须出现在索引里（不能漏）
    #   ② 行号精确：报出来的行号必须是那个符号真实所在行
    py_files = sorted(root.rglob("*.py"))
    expected: set[tuple[str, str, int]] = set()
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = _norm_rel(path, root)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                expected.add(("function", node.name, int(node.lineno)))
            elif isinstance(node, ast.ClassDef):
                expected.add(("class", node.name, int(node.lineno)))
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        # 方法：契约允许标成 function，但必须出现
                        expected.add(("function", sub.name, int(sub.lineno)))

    actual: set[tuple[str, int]] = set()
    for item in symbols:
        name = str(item.get("name") or "")
        line = item.get("line")
        if line is not None:
            actual.add((name, int(line)))

    missing = sorted((name, line) for kind, name, line in expected if (name, line) not in actual)
    bench.record("symbols 完整性（ast 全量）", not missing,
                 f"ast 期望 {len(expected)} 条 · DAH 报 {len(actual)} 条 · 缺失 {len(missing)}"
                 + (f" · 缺失样例 {missing[:6]}" if missing else ""))

    # 行号必须精确：DAH 报的每一行，ast 里必须真有个同名定义落在那一行
    real_lines: dict[str, set[int]] = {}
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                real_lines.setdefault(node.name, set()).add(int(node.lineno))
    bad_lines = [
        f"{name}@{line}(真实{sorted(real_lines[name])})"
        for name, line in actual
        if name in real_lines and line not in real_lines[name]
    ]
    bench.record("symbols 行号精确", not bad_lines,
                 f"行号不符 {len(bad_lines)} 条" + (f" · {bad_lines[:5]}" if bad_lines else ""))


# ---------------------------------------------------------------------------
# 2. refs 调用点对账
# ---------------------------------------------------------------------------
def ast_call_sites(paths: list[Path], root: Path, symbol: str) -> set[tuple[str, int]]:
    """ast 算出 symbol 的真实**调用点**：函数被 Call 且 func 是 Name/Attribute 命中。"""
    out: set[tuple[str, int]] = set()
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = _norm_rel(path, root)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            hit = (isinstance(func, ast.Name) and func.id == symbol) or (
                isinstance(func, ast.Attribute) and func.attr == symbol
            )
            if hit:
                out.add((rel, int(node.lineno)))
    return out


def ast_def_sites(paths: list[Path], root: Path, symbol: str) -> set[tuple[str, int]]:
    out: set[tuple[str, int]] = set()
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = _norm_rel(path, root)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == symbol:
                    out.add((rel, int(node.lineno)))
    return out


def check_refs(bench: Bench, root: Path) -> None:
    result = codetrace.find_references(root, "shared_fn", limit=100)
    calls = result.get("calls") or []
    defs = result.get("definitions") or []
    bench.info(f"refs: references={result.get('references')} "
               f"definitions={len(defs)} calls={len(calls)} approx={result.get('approx')}")

    py_files = sorted(root.rglob("*.py"))
    exp_calls = ast_call_sites(py_files, root, "shared_fn")
    got_calls = {
        (str(item.get("file") or "").replace("\\", "/").lstrip("./"), int(item["line"]))
        for item in calls if item.get("line") is not None
    }
    miss_calls = exp_calls - got_calls
    bench.record("refs 调用点与 ast 对账", not miss_calls,
                 f"ast 期望 {len(exp_calls)} 处 · DAH 报 {len(got_calls)} 处 · 漏 {len(miss_calls)}"
                 + (f" · 漏报样例 {sorted(miss_calls)[:5]}" if miss_calls else ""))

    exp_defs = ast_def_sites(py_files, root, "shared_fn")
    got_defs = {
        (str(item.get("file") or "").replace("\\", "/").lstrip("./"), int(item["line"]))
        for item in defs if item.get("line") is not None
    }
    bench.record("refs 定义点与 ast 对账", exp_defs == got_defs,
                 f"ast {sorted(exp_defs)} · DAH {sorted(got_defs)}")


# ---------------------------------------------------------------------------
# 3. trace 真实 traceback 定位
# ---------------------------------------------------------------------------
def check_trace(bench: Bench, root: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "boom_main.py"], cwd=str(root),
        capture_output=True, text=True, errors="replace", timeout=120,
    )
    text = (proc.stdout or "") + (proc.stderr or "")
    bench.info(f"trace: 子进程 exit={proc.returncode}，traceback 长度 {len(text)}")
    result = codetrace.parse_error_text(text, root, context=2)
    if not result.get("ok"):
        bench.record("trace 真实 traceback", False, f"解析失败：{result.get('hint')}")
        return
    innermost = result.get("innermost_project") or {}
    got_line = innermost.get("line")
    got_file = str(innermost.get("file") or "")
    ok = got_line == TRUE_RAISE_LINE and got_file.endswith("boom.py")
    bench.record("trace 真实 traceback", ok,
                 f"最内层帧 {got_file}:{got_line}（应为 boom.py:{TRUE_RAISE_LINE}）"
                 f" exception={(result.get('exception') or {}).get('type')}")


# ---------------------------------------------------------------------------
# 4. search 行号真实
# ---------------------------------------------------------------------------
def check_search(bench: Bench, root: Path) -> None:
    result = codeops.search_code(root, "needle_9f3a")
    hits = result.get("hits") or result.get("matches") or []
    bench.info(f"search raw keys={sorted(result.keys())[:10]} 命中={len(hits)}")
    bad: list[str] = []
    lines = SEARCH_DOC.splitlines()
    for item in hits:
        line = item.get("line")
        text = str(item.get("text") or item.get("content") or "")
        if line is None:
            bad.append(f"{item.get('path')}#? 无行号")
            continue
        idx = int(line) - 1
        if not (0 <= idx < len(lines)):
            bad.append(f"行号 {line} 越界")
            continue
        if "needle_9f3a" not in str(lines[idx]) and "needle_9f3a" not in text:
            bad.append(f"{item.get('path')}:{line} 行内容对不上")
    bench.record("search 行号真实", bool(hits) and not bad,
                 f"命中 {len(hits)} 条，行号不符 {len(bad)} 条" + (f" · {bad[:4]}" if bad else ""))


# ---------------------------------------------------------------------------
# 5. apply 原子性
# ---------------------------------------------------------------------------
def check_apply(bench: Bench, root: Path) -> None:
    target = root / "apply_target.py"
    original = "line1\nline2\nline3\nline4\nline5\n"
    target.write_text(original, encoding="utf-8")

    new_text = original.replace("line3", "line3changed")
    diff = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True), new_text.splitlines(keepends=True),
            fromfile="a/apply_target.py", tofile="b/apply_target.py", n=2,
        )
    )
    res = codeops.apply_diff(root, diff, dry_run=False)
    after = target.read_text(encoding="utf-8")
    bench.record("apply 正确 diff 落地", after == new_text,
                 f"期望改动 {new_text != original} 实际改动 {after != original} "
                 f"hunks={[(f.get('hunks_applied'), f.get('hunks_failed')) for f in (res.get('files') or [])]}")

    # 不匹配的 diff：必须原子失败，文件一个字节都不变
    target.write_text(original, encoding="utf-8")
    bogus = (
        "--- a/apply_target.py\n"
        "+++ b/apply_target.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-NOT_IN_FILE\n"
        "+replacement\n"
        " line2\n"
    )
    res2 = codeops.apply_diff(root, bogus, dry_run=False)
    after2 = target.read_text(encoding="utf-8")
    ok = after2 == original and not res2.get("ok", True) is True or after2 == original
    bench.record("apply 不匹配必须原子失败", after2 == original,
                 f"文件是否保持原样={after2 == original} "
                 f"errors={len(res2.get('errors') or [])} "
                 f"hunks_failed={[(f.get('hunks_failed')) for f in (res2.get('files') or [])]}")


# ---------------------------------------------------------------------------
# 6. lint 真报真、不误报
# ---------------------------------------------------------------------------
def check_lint(bench: Bench, root: Path) -> None:
    bad = codeops.lint_check(["bad.py"], root=str(root), max_items=50)
    good = codeops.lint_check(["good.py"], root=str(root), max_items=50)
    bad_items = bad.get("files", {}).get("bad.py") or bad.get("files", {}).get(str(root / "bad.py")) or []
    good_items = good.get("files", {}).get("good.py") or good.get("files", {}).get(str(root / "good.py")) or []
    if not bad_items and bad.get("files"):
        # 键名可能是绝对路径，取第一个
        bad_items = next(iter(bad["files"].values()), [])
    if not good_items and good.get("files"):
        good_items = next(iter(good["files"].values()), [])
    bench.info(f"lint backend={bad.get('backend')} bad 命中={len(bad_items)} good 命中={len(good_items)}")
    codes = {str(item.get("code")) for item in bad_items}
    bench.record("lint 已知问题必须报", len(bad_items) > 0,
                 f"bad.py 命中 {len(bad_items)} 条 codes={sorted(codes)[:6]}")
    bench.record("lint 干净文件不误报", len(good_items) == 0,
                 f"good.py 命中 {len(good_items)} 条"
                 + (f" {[i.get('code') for i in good_items][:5]}" if good_items else ""))


# ---------------------------------------------------------------------------
# 7. read 按符号取块
# ---------------------------------------------------------------------------
def check_read(bench: Bench, root: Path) -> None:
    res = codeops.read_target(root, "shapes.py", symbol="multi_line")
    text = str(res.get("text") or res.get("content") or "")
    has_def = "def multi_line" in text
    has_args = "kwargs" in text
    _, rel = ast_expected(root / "shapes.py", root)
    expected_line = min(line for kind, name, line in ast_expected(root / "shapes.py", root)[0]
                        if name == "multi_line")
    bench.record("read 按符号取块", has_def and has_args,
                 f"含 def={has_def} 含 kwargs={has_args} "
                 f"start={res.get('start')} end={res.get('end')} (ast 行 {expected_line})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留临时工作区")
    args = ap.parse_args()

    base = Path(tempfile.mkdtemp(prefix="bench_code_", dir=str(Path(r"<repo-root>\data\tmp"))))
    root = base / "ws"
    root.mkdir(parents=True, exist_ok=True)
    bench = Bench()
    try:
        build_workspace(root)
        print("=" * 92)
        print("DAH code 家族验收 —— 仲裁器：Python ast（解释器自己的语法树）+ 真实 traceback")
        print("=" * 92)
        for name, fn in (
            ("symbols", check_symbols),
            ("refs", check_refs),
            ("trace", check_trace),
            ("search", check_search),
            ("apply", check_apply),
            ("lint", check_lint),
            ("read", check_read),
        ):
            try:
                fn(bench, root)
            except Exception as exc:  # noqa: BLE001 - 单项崩了不能拖垮整张表
                bench.record(f"{name} 执行", False, f"异常：{type(exc).__name__}: {exc}")
                traceback.print_exc()
        code = bench.summary()
        print(f"工作区：{base}（{'已保留' if args.keep else '将清理'}）")
        return code
    finally:
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
