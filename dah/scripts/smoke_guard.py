"""开发期冒烟：验证 dah.guard_bridge 能真实驱动用户已有 guard sidecar。

运行：<slm2-root>\\.venv\\Scripts\\python.exe scripts\\smoke_guard.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dah.guard_bridge import GuardBridge  # noqa: E402
from dah import util  # noqa: E402

SPEC = """# smoke-app 冒烟项目

## 目标

交付一个两文件 Python 小项目：计算器模块 + 入口，仅标准库。

## 目录结构

```text
calc.py
main.py
```

## 公开接口

```python
# calc.py
def add(a, b) -> int
```

## 命令行

```text
python main.py
```

## 依赖

仅使用标准库（无第三方依赖）。

## 硬约束

- 仅标准库
"""


def main() -> int:
    workspace = ROOT / "data" / "tmp_smoke" / "guard"
    if workspace.exists():
        shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True)
    util.write_text(workspace / "SPEC.md", SPEC)
    util.write_text(workspace / "calc.py", "def add(a, b):\n    return a + b\n")
    util.write_text(workspace / "main.py", "from calc import add\n\n\ndef main():\n    print(add(2, 3))\n\n\nif __name__ == '__main__':\n    main()\n")
    bridge = GuardBridge(workspace, goal="冒烟", title="smoke")
    print("available:", bridge.available)
    init = bridge.init()
    print("init:", init.get("ok"), init.get("project", {}).get("project_id"))
    contract = bridge.contract(goal_text=SPEC, spec_path="SPEC.md")
    print("contract ok:", contract.get("ok"), "files:", contract.get("files"))
    plan = bridge.plan(
        [
            {"task_id": "t1", "title": "calc", "files": ["calc.py"], "depends_on": []},
            {"task_id": "t2", "title": "main", "files": ["main.py"], "depends_on": ["t1"]},
        ]
    )
    print("plan ok:", plan.get("ok"), "layers:", [(item["layer"], [t["task_id"] for t in item["tasks"]]) for item in plan.get("layers", [])])
    for seq in (1, 2):
        gate = bridge.gate("milestone", seq)
        print(f"gate L{seq}:", gate.get("ok"), gate.get("status"), [item.get("name") for item in gate.get("checks", []) if item.get("status") == "failed"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
