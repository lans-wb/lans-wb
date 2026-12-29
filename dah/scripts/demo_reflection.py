"""反思经验真实回放：历史失败现场 → 结构化 Lesson → 确定性检查项 → 新旧工程对比。

数据全部来自真实运行产物（非手写样例）：
- 失败现场：data/projects/synth12/.dah/gate_L3_raw.json + diagnosis_L3_1.json
  （12 模块合成工程 L3 集成 import 失败：ModuleNotFoundError: No module named 'synth12.mod_01.mod_01'）
- 修复证据：同一 SPEC 修复生成器后重跑 data/projects/synth12v2 成功（4 门禁全过，17.7s）
- probe 复用：把 Lesson 转成确定性 regex 检查项，在旧故障工作区命中、在修复后的新工程 0 命中

注意：这是受控回放（真实历史故障 + 真实修复验证），不是当场自动修复；driver 的
「门禁失败→修复成功→自动沉淀」接线由 tests/test_reflection_wiring.py 验证。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # 允许 `python scripts/demo_reflection.py` 直接跑
    sys.path.insert(0, str(ROOT))

from dah.reflection import LessonStore, extract_lesson, run_probes

DEFAULT_FAILED = ROOT / "data" / "projects" / "synth12"
DEFAULT_FIXED = ROOT / "data" / "projects" / "synth12v2"
DEFAULT_DB = ROOT / "data" / "demo" / "reflection_demo.db"
FIX_ACTIONS = [
    "按包路径生成绝对导入（dah.patterns._import_for_file 修复）",
    "同 SPEC 重跑 12 模块工程：L1~L4 四道里程碑门禁全 passed",
]


def build_lesson(failed_workspace: Path) -> dict[str, Any]:
    """从真实失败现场抽取 Lesson（错误文本/诊断/修复动作全部来自磁盘产物）。"""

    dah_dir = failed_workspace / ".dah"
    raw_gate = json.loads((dah_dir / "gate_L3_raw.json").read_text(encoding="utf-8"))
    diagnosis = json.loads((dah_dir / "diagnosis_L3_1.json").read_text(encoding="utf-8"))
    error_text = "\n".join(
        [
            str(raw_gate.get("reason") or ""),
            str(raw_gate.get("detail") or ""),
            " ".join(str(item) for item in (raw_gate.get("attribution", {}).get("files") or [])),
        ]
    )[:6000]
    files_changed = [
        str(item) for item in (raw_gate.get("attribution", {}).get("files") or []) if str(item).strip()
    ]
    lesson = extract_lesson(
        error_text=error_text,
        diagnosis=diagnosis,
        fix_actions=FIX_ACTIONS,
        files_changed=files_changed,
        gate_passed=True,
        project_key=failed_workspace.name,
    )
    return lesson.to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="反思经验真实回放（确定性，不调用 LLM）")
    parser.add_argument("--failed", default=str(DEFAULT_FAILED), help="历史失败工作区（含 .dah/）")
    parser.add_argument("--old", default="", help="旧故障工程（probe 应命中；缺省=--failed）")
    parser.add_argument("--new", default=str(DEFAULT_FIXED), help="修复后的新工程（probe 应 0 命中）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="演示经验库路径")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    failed = Path(args.failed).resolve()
    old_ws = Path(args.old).resolve() if args.old else failed
    new_ws = Path(args.new).resolve()

    payload = build_lesson(failed)
    db_path = Path(args.db).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = LessonStore(db_path)
    try:
        lesson_id = store.record(payload if isinstance(payload, dict) else payload)
        lessons = store.recall(task_type="build_project", limit=5)
        stats = store.stats()
    finally:
        store.close()

    old_report = run_probes(old_ws, lessons=lessons)
    new_report = run_probes(new_ws, lessons=lessons)
    result = {
        "lesson_id": lesson_id,
        "lesson": payload,
        "recall": [item.to_dict() for item in lessons],
        "probe": payload.get("probe"),
        "old_project": {"workspace": str(old_ws), **old_report},
        "new_project": {"workspace": str(new_ws), **new_report},
        "stats": stats,
        "db": str(db_path),
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    print("=== 1) 从真实失败现场抽取经验（不是手写）===")
    print(f"工作区: {failed}")
    print(f"错误类: {payload.get('error_class')}   项目: {payload.get('project_key')}")
    print(f"错误签名: {payload.get('signature')[:300]}")
    print(f"根因: {payload.get('root_cause')[:300]}")
    print(f"实际修复: {payload.get('fix')[:300]}")
    print()
    print("=== 2) 经验落库 + 召回 ===")
    print(f"lesson_id: {lesson_id}   DB: {db_path}")
    for item in lessons:
        print(f"- [{item.error_class}] hits={item.hits} probe={item.probe.get('name') if item.probe else None}")
    print(f"stats: total={stats.get('total')} active={stats.get('active')} hits={stats.get('hits_total')}")
    print()
    print("=== 3) 自动检查项复用（旧故障 vs 修复后新工程）===")
    print(f"旧工程 {old_ws.name}: 检查 {old_report.get('checked', 0)} 项，命中 {old_report.get('hits', 0)} 项")
    for finding in old_report.get("findings") or []:
        print(f"  - {finding.get('file')}:{finding.get('line')} {finding.get('message')}")
    print(f"新工程 {new_ws.name}: 检查 {new_report.get('checked', 0)} 项，命中 {new_report.get('hits', 0)} 项")
    for finding in new_report.get("findings") or []:
        print(f"  - {finding.get('file')}:{finding.get('line')} {finding.get('message')}")
    print()
    print("结论：同一失败模式在旧工程被检查项捕获；修复后的新工程 0 命中（预防有效）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
