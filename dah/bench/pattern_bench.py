"""确定性代码生成器基准：crud-cli / data-report / http-json-api 三类型的解析/生成/落盘/编译耗时。

用法：
    python bench/pattern_bench.py --json
    python bench/pattern_bench.py --out data/bench/patterns.json

输出：{"generated_at", "python", "kinds": [{kind, files, parse_ms, generate_ms, write_ms, compile_ms, compile_ok}], "summary"}
"""

from __future__ import annotations

import argparse
import ast
import compileall
import contextlib
import io
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # 允许 `python bench/pattern_bench.py` 直接运行
    sys.path.insert(0, str(REPO_ROOT))

from dah import paths, util  # noqa: E402
from dah.patterns import generate_all, parse_blueprint, validate_blueprint  # noqa: E402


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


def _demo_spec(name: str) -> str:
    source = (REPO_ROOT / "dah" / "demo.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise ValueError(f"未找到 demo SPEC: {name}")


def _report_spec() -> str:
    from dah.bigproject.stress import synthetic_spec

    return str(synthetic_spec(4, "data-report"))


def _http_spec() -> str:
    from dah.patterns.generator import default_modules
    from dah.schemas import Blueprint, CLISpec, EntitySpec, FieldSpec, OperationSpec

    blueprint = Blueprint(
        name="bench-http-api",
        kind="http-json-api",
        storage="sqlite",
        entity=EntitySpec(
            name="Task",
            table="tasks",
            id_field="id",
            fields=[
                FieldSpec(name="id", type="int"),
                FieldSpec(name="title", type="str"),
                FieldSpec(name="status", type="str", default="todo"),
                FieldSpec(name="priority", type="int", default=3),
            ],
        ),
        operations=[
            OperationSpec(name="add", command="create", args=["title", "status", "priority"]),
            OperationSpec(name="list", command="list"),
            OperationSpec(name="get", command="get"),
            OperationSpec(name="update", command="update", args=["status", "title", "priority"]),
            OperationSpec(name="delete", command="delete"),
            OperationSpec(name="search", command="search", opts=["keyword"]),
            OperationSpec(name="sum", command="summary", field="priority", group_by="status"),
        ],
        cli=CLISpec(prog="bench-http-api", entry="main.py", commands=["create", "list", "get"], selftest=True),
    )
    blueprint.modules = default_modules(blueprint)
    payload = {
        "name": blueprint.name,
        "kind": blueprint.kind,
        "storage": blueprint.storage,
        "entity": {
            "name": blueprint.entity.name,
            "table": blueprint.entity.table,
            "id_field": blueprint.entity.id_field,
            "fields": [
                {"name": item.name, "type": item.type, "required": item.required, "default": item.default}
                for item in blueprint.entity.fields
            ],
        },
        "operations": [
            {
                "name": operation.name,
                "command": operation.command,
                "args": list(operation.args),
                "opts": list(operation.opts),
                "field": operation.field,
                "group_by": operation.group_by,
            }
            for operation in blueprint.operations
        ],
        "cli": {
            "prog": blueprint.cli.prog,
            "entry": blueprint.cli.entry,
            "commands": list(blueprint.cli.commands),
            "selftest": True,
        },
        "modules": dict(blueprint.modules),
        "interfaces": [
            "# bench_http_api/service.py",
            'def add_task(store, title, status="todo", priority=3) -> dict',
            "def list_tasks(store) -> list[dict]",
            "def get_task(store, item_id) -> dict",
            "def update_task(store, item_id, **fields) -> dict",
            "def delete_task(store, item_id) -> bool",
            "def search_tasks(store, keyword) -> list[dict]",
            'def summarize(store, field="priority", group_by="status") -> dict',
        ],
    }
    return "# bench-http-api\n\n## 蓝图\n\n```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```\n"


def run_kind(kind: str, spec_text: str) -> dict[str, Any]:
    """测量单个类型的 parse → generate → write → compileall 耗时。"""

    started = time.perf_counter()
    mark = time.perf_counter()
    blueprint = parse_blueprint(spec_text)
    parse_ms = _ms(mark)
    problems = validate_blueprint(blueprint)
    mark = time.perf_counter()
    files = generate_all(blueprint)
    generate_ms = _ms(mark)
    temp = Path(tempfile.mkdtemp(prefix=f"dah-pattern-{kind}-"))
    mark = time.perf_counter()
    try:
        for relative, content in files.items():
            target = temp / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        write_ms = _ms(mark)
        mark = time.perf_counter()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            try:
                compile_ok = bool(compileall.compile_dir(str(temp), quiet=1, force=True))
            except Exception:  # noqa: BLE001
                compile_ok = False
        compile_ms = _ms(mark)
    finally:
        shutil.rmtree(temp, ignore_errors=True)
    return {
        "kind": kind,
        "files": len(files),
        "problems": problems,
        "parse_ms": parse_ms,
        "generate_ms": generate_ms,
        "write_ms": write_ms,
        "compile_ms": compile_ms,
        "compile_ok": compile_ok,
        "total_ms": _ms(started),
    }


def run_bench() -> dict[str, Any]:
    """跑三类型基准并返回汇总（不落盘）。"""

    results = [
        run_kind("crud-cli", _demo_spec("EXPENSE_SPEC")),
        run_kind("data-report", _report_spec()),
        run_kind("http-json-api", _http_spec()),
    ]
    return {
        "generated_at": util.now_iso(),
        "python": sys.version.split()[0],
        "kinds": results,
        "summary": {
            "kinds": [item["kind"] for item in results],
            "all_generated": all(item["files"] > 0 and not item["problems"] for item in results),
            "all_compiled": all(item["compile_ok"] for item in results),
            "max_generate_ms": max((item["generate_ms"] for item in results), default=0.0),
        },
    }


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：写 data/bench/patterns.json 或打印 JSON。"""

    parser = argparse.ArgumentParser(prog="pattern-bench", description="DAH 代码生成器三类型基准")
    parser.add_argument("--out", default=str(paths.DATA_DIR / "bench" / "patterns.json"))
    parser.add_argument("--json", action="store_true", help="打印 JSON 到 stdout")
    args = parser.parse_args(list(argv) if argv is not None else None)
    payload = run_bench()
    util.write_json(Path(args.out), payload)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"基准完成 -> {args.out}")
        print(f"{'kind':<14} {'files':>5} {'parse':>8} {'generate':>10} {'write':>8} {'compile':>9} {'ok':>4}")
        for item in payload["kinds"]:
            print(
                f"{item['kind']:<14} {item['files']:>5} {item['parse_ms']:>8.2f} {item['generate_ms']:>10.2f} "
                f"{item['write_ms']:>8.2f} {item['compile_ms']:>9.2f} {str(item['compile_ok']):>4}"
            )
        print(payload["summary"])
    return 0 if payload["summary"]["all_generated"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
