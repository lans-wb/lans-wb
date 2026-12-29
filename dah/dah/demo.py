"""内置演示：用两份结构化 SPEC 真实交付两个多文件 Python CLI 项目。

OWNED BY Lead。演示不是"假 demo"：每个项目都会走
    SPEC → guard 契约冻结 → 任务 DAG → 确定性生成代码 → 逐层里程碑门禁 → 交付报告，
验收由 guard 独立执行（compile/import/pytest/entry），代码生成器只负责按蓝图产出。

运行：
    python -m dah demo            # 里程碑门禁（快）
    python -m dah demo --cleanroom  # 加一次性干净环境终验（慢，但这是交付硬门禁）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import paths, util
from .spec import from_markdown
from .project import ProjectDriver


EXPENSE_SPEC = """# expense-cli 本地记账命令行工具

## 目标

交付一个纯标准库的本地记账 CLI：支持新增支出、列出支出、按关键字查询、按分类汇总金额；
数据持久化到 JSON 文件；带 pytest 测试与 run.bat 一键运行。

## 预期结果

用户可执行 `python main.py add --date 2026-01-01 --category food --amount 23`、
`python main.py list`、`python main.py search --keyword food`、`python main.py sum --group-by category`，
退出码 0/1/2 稳定；`pytest` 全绿。

## 目录结构

```text
expense_cli/__init__.py
expense_cli/models.py
expense_cli/store.py
expense_cli/service.py
expense_cli/cli.py
main.py
tests/test_store.py
tests/test_cli.py
README.md
run.bat
```

## 公开接口

```python
# expense_cli/service.py
def add_expense(store, date, category, amount, note="") -> dict
def list_expenses(store) -> list[dict]
def search_expenses(store, keyword) -> list[dict]
def summarize(store, field="amount", group_by="category") -> dict
```

## 命令行

```text
python main.py add --date 2026-01-01 --category food --amount 23
python main.py list
python main.py search --keyword food
python main.py sum --group-by category
```

## 依赖

仅使用标准库（无第三方依赖）。

## 硬约束

- 仅标准库
- JSON 文件原子写入，缺失文件按空集合处理
- id 生成使用 max(已有 id)+1，删除后不重复
- 公开接口签名不可改

## 成功标准

- python -m pytest 通过
- python main.py --help 退出码 0
- 四个 CLI 子命令可用

## 范围

- 范围内：上述文件与命令
- 范围外：图形界面、网络同步、多用户

## 假设

- Python 3.10+
- 数据文件为当前目录下 expenses.json

## 蓝图

```json
{
  "name": "expense-cli",
  "kind": "crud-cli",
  "storage": "json",
  "entity": {
    "name": "Expense",
    "table": "expenses",
    "id_field": "id",
    "fields": [
      {"name": "id", "type": "int"},
      {"name": "date", "type": "str"},
      {"name": "category", "type": "str"},
      {"name": "amount", "type": "int"},
      {"name": "note", "type": "str", "required": false, "default": ""}
    ]
  },
  "operations": [
    {"name": "add", "command": "add", "args": ["date", "category", "amount", "note"], "description": "新增支出"},
    {"name": "list", "command": "list", "description": "列出全部支出"},
    {"name": "search", "command": "search", "opts": ["keyword"], "description": "按关键字查询"},
    {"name": "sum", "command": "sum", "field": "amount", "group_by": "category", "description": "按分类汇总金额"}
  ],
  "cli": {"prog": "expense", "entry": "main.py", "commands": ["add", "list", "search", "sum"], "selftest": true},
  "modules": {
    "expense_cli/__init__.py": "init",
    "expense_cli/models.py": "models",
    "expense_cli/store.py": "store",
    "expense_cli/service.py": "service",
    "expense_cli/cli.py": "cli",
    "main.py": "entry",
    "tests/test_store.py": "test_store",
    "tests/test_cli.py": "test_cli",
    "README.md": "readme",
    "run.bat": "run_bat"
  },
  "dependencies": [],
  "quality": ["stdlib-only", "atomic-write", "deterministic"],
  "acceptance": [
    "pytest 全绿",
    "python main.py --help 退出码 0",
    "add/list/search/sum 四个子命令可用"
  ],
  "interfaces": [
    "# expense_cli/service.py",
    "def add_expense(store, date, category, amount, note=\\"\\") -> dict",
    "def list_expenses(store) -> list[dict]",
    "def search_expenses(store, keyword) -> list[dict]",
    "def summarize(store, field=\\"amount\\", group_by=\\"category\\") -> dict"
  ]
}
```
"""


TASK_SPEC = """# task-cli 任务清单命令行工具

## 目标

交付一个纯标准库的任务清单 CLI：支持新增任务、列出任务、更新状态、删除任务、按关键字搜索；
数据持久化到 JSON 文件；带 pytest 测试与 run.bat 一键运行。

## 预期结果

用户可执行 `python main.py add --title 写报告 --status todo --due 2026-02-01 --priority 3`、
`python main.py list`、`python main.py update --id 1 --status done`、`python main.py delete --id 1`、
`python main.py search --keyword 报告`，退出码稳定；`pytest` 全绿。

## 目录结构

```text
task_cli/__init__.py
task_cli/models.py
task_cli/store.py
task_cli/service.py
task_cli/cli.py
main.py
tests/test_store.py
tests/test_cli.py
README.md
run.bat
```

## 公开接口

```python
# task_cli/service.py
def add_task(store, title, status="todo", due="", priority=3) -> dict
def list_tasks(store) -> list[dict]
def update_task(store, item_id, **fields) -> dict
def delete_task(store, item_id) -> bool
def search_tasks(store, keyword) -> list[dict]
```

## 命令行

```text
python main.py add --title 写报告 --status todo --due 2026-02-01 --priority 3
python main.py list
python main.py update --id 1 --status done
python main.py delete --id 1
python main.py search --keyword 报告
```

## 依赖

仅使用标准库（无第三方依赖）。

## 硬约束

- 仅标准库
- JSON 文件原子写入，缺失文件按空集合处理
- id 生成使用 max(已有 id)+1，删除后不重复
- 公开接口签名不可改

## 成功标准

- python -m pytest 通过
- python main.py --help 退出码 0
- add/list/update/delete/search 五个子命令可用

## 范围

- 范围内：上述文件与命令
- 范围外：图形界面、多用户、提醒推送

## 假设

- Python 3.10+
- 数据文件为当前目录下 tasks.json

## 蓝图

```json
{
  "name": "task-cli",
  "kind": "crud-cli",
  "storage": "json",
  "entity": {
    "name": "Task",
    "table": "tasks",
    "id_field": "id",
    "fields": [
      {"name": "id", "type": "int"},
      {"name": "title", "type": "str"},
      {"name": "status", "type": "str", "default": "todo"},
      {"name": "due", "type": "str", "required": false, "default": ""},
      {"name": "priority", "type": "int", "default": 3}
    ]
  },
  "operations": [
    {"name": "add", "command": "add", "args": ["title", "status", "due", "priority"], "description": "新增任务"},
    {"name": "list", "command": "list", "description": "列出全部任务"},
    {"name": "update", "command": "update", "opts": ["id"], "args": ["status", "title", "due", "priority"], "description": "更新任务"},
    {"name": "delete", "command": "delete", "opts": ["id"], "description": "删除任务"},
    {"name": "search", "command": "search", "opts": ["keyword"], "description": "按关键字搜索"}
  ],
  "cli": {"prog": "task", "entry": "main.py", "commands": ["add", "list", "update", "delete", "search"], "selftest": true},
  "modules": {
    "task_cli/__init__.py": "init",
    "task_cli/models.py": "models",
    "task_cli/store.py": "store",
    "task_cli/service.py": "service",
    "task_cli/cli.py": "cli",
    "main.py": "entry",
    "tests/test_store.py": "test_store",
    "tests/test_cli.py": "test_cli",
    "README.md": "readme",
    "run.bat": "run_bat"
  },
  "dependencies": [],
  "quality": ["stdlib-only", "atomic-write", "deterministic"],
  "acceptance": [
    "pytest 全绿",
    "python main.py --help 退出码 0",
    "add/list/update/delete/search 五个子命令可用"
  ],
  "interfaces": [
    "# task_cli/service.py",
    "def add_task(store, title, status=\\"todo\\", due=\\"\\", priority=3) -> dict",
    "def list_tasks(store) -> list[dict]",
    "def update_task(store, item_id, **fields) -> dict",
    "def delete_task(store, item_id) -> bool",
    "def search_tasks(store, keyword) -> list[dict]"
  ]
}
```
"""


SALES_SPEC = """# sales-report 销售 CSV 分组汇总 CLI

## 目标

交付一个纯标准库的销售报表 CLI：读取 CSV（region,product,amount），按区域/产品分组汇总金额，
按合计降序输出 markdown 或 JSON；带 pytest 测试与 run.bat 一键运行。

## 预期结果

`python main.py report --group-by region --amount amount --format markdown` 输出分组汇总表；
`pytest` 全绿；`python main.py --help` 退出码 0。

## 目录结构

```text
sales_report/__init__.py
sales_report/report.py
sales_report/cli.py
main.py
data/sales.csv
tests/test_report.py
tests/test_cli.py
README.md
run.bat
```

## 公开接口

```python
# sales_report/report.py
def load_csv(path) -> list[dict]
def aggregate(rows, group_key, amount_key) -> dict
def counts(rows, group_key) -> dict
def format_report(totals, group_key="region", fmt="markdown") -> str
```

## 命令行

```text
python main.py report --group-by region --amount amount --format markdown
python main.py report --group-by product --amount amount --format json
```

## 依赖

仅使用标准库（无第三方依赖）。

## 硬约束

- 仅标准库
- CSV 读取使用 utf-8-sig，坏行跳过
- 金额聚合后按合计降序
- 公开接口签名不可改

## 成功标准

- python -m pytest 通过
- python main.py --help 退出码 0
- report 子命令可输出分组汇总

## 范围

- 范围内：上述文件与 report 子命令
- 范围外：数据库、Web 界面

## 假设

- Python 3.10+
- 输入 CSV 含 region,product,amount 三列

## 蓝图

```json
{
  "name": "sales-report",
  "kind": "data-report",
  "storage": "csv",
  "entity": {
    "name": "Sale",
    "table": "sales",
    "id_field": "id",
    "fields": [
      {"name": "region", "type": "str"},
      {"name": "product", "type": "str"},
      {"name": "amount", "type": "float"}
    ]
  },
  "operations": [
    {"name": "report", "command": "report", "field": "amount", "group_by": "region", "description": "分组汇总"},
    {"name": "sum", "command": "report", "field": "amount", "group_by": "region", "description": "按合计降序"}
  ],
  "cli": {"prog": "sales-report", "entry": "main.py", "commands": ["report"], "selftest": true},
  "modules": {
    "sales_report/__init__.py": "init",
    "sales_report/report.py": "report",
    "sales_report/cli.py": "cli",
    "main.py": "entry",
    "data/sales.csv": "data",
    "tests/test_report.py": "test_report",
    "tests/test_cli.py": "test_cli",
    "README.md": "readme",
    "run.bat": "run_bat"
  },
  "dependencies": [],
  "quality": ["stdlib-only", "deterministic"],
  "acceptance": ["pytest 全绿", "main.py --help rc=0", "report 输出按合计降序"],
  "interfaces": [
    "# sales_report/report.py",
    "def load_csv(path) -> list[dict]",
    "def aggregate(rows, group_key, amount_key) -> dict",
    "def counts(rows, group_key) -> dict",
    "def format_report(totals, group_key=\\"region\\", fmt=\\"markdown\\") -> str"
  ]
}
```
"""


DEMOS = {
    "expense-cli": EXPENSE_SPEC,
    "task-cli": TASK_SPEC,
    "sales-report": SALES_SPEC,
}


def _run_one(name: str, spec_markdown: str, *, cleanroom: bool, root: Path) -> dict:
    workspace = root / name
    if workspace.exists():
        import shutil

        shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True, exist_ok=True)
    util.write_text(workspace / "SPEC.md", spec_markdown)
    spec = from_markdown(spec_markdown)
    spec.project_key = name
    driver = ProjectDriver(
        workspace,
        spec,
        cleanroom=cleanroom,
        max_repairs=2,
        spec_text=spec_markdown,
        reporter=lambda message: print(f"  [{name}] {message}"),
    )
    result = driver.run()
    return result.to_dict()


def run_demo(*, cleanroom: bool = False, keep: bool = False) -> int:
    root = paths.DATA_DIR / "demo"
    root.mkdir(parents=True, exist_ok=True)
    util.write_text(root / "expense-cli.md", EXPENSE_SPEC)
    util.write_text(root / "task-cli.md", TASK_SPEC)
    summary: dict[str, object] = {"cleanroom": cleanroom, "projects": {}}
    all_ok = True
    for name, spec_markdown in DEMOS.items():
        print(f"=== demo: {name} ===")
        payload = _run_one(name, spec_markdown, cleanroom=cleanroom, root=root)
        summary["projects"][name] = {
            "status": payload.get("status"),
            "phase": payload.get("phase"),
            "gates": [(gate.get("kind"), gate.get("status")) for gate in payload.get("gates", [])],
            "files_written": len(payload.get("files_written", [])),
            "duration_ms": payload.get("duration_ms"),
            "workspace": payload.get("workspace"),
        }
        print(
            f"=== {name}: status={payload.get('status')} phase={payload.get('phase')} "
            f"files={len(payload.get('files_written', []))} duration={payload.get('duration_ms')}ms"
        )
        if payload.get("status") != "success":
            all_ok = False
            for action in payload.get("next_actions", [])[:3]:
                print(f"    next: {action}")
    summary["ok"] = all_ok
    util.write_json(root / "demo_result.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1
