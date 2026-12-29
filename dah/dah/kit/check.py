"""注册表自检 CLI：`python -m dah.kit.check`。

用途（开发期/交付期都跑）：

    1) 校验所有已落地家族模块的 SPEC 是否合规（名字/子命令/关键词/示例/安全标签）；
    2) 跨家族关键词撞车检查（路由歧义源）；
    3) `--smoke` 对每个家族的默认子命令做一次空参调用，确认 handler 不抛异常、payload 形状合法；
    4) `--json` 给机器读（bench/验收脚本用）。

退出码：0=无错误（允许 missing，因为家族可以分批落地）；1=有错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from . import REGISTRY, capability_lines, stats, validate, warnings
from .spec import PAYLOAD_KEYS


def smoke(timeout_budget: int = 600) -> list[dict[str, Any]]:
    """每个家族默认子命令空参冒烟：只验证「不抛异常 + payload 形状合法」。"""
    rows: list[dict[str, Any]] = []
    for name, spec in REGISTRY.specs.items():
        sub = spec.default_sub
        started = time.perf_counter()
        try:
            payload = REGISTRY.call(name, "", {"sub": sub}, timeout_budget)
        except Exception as exc:  # noqa: BLE001 - 冒烟本身就要抓异常
            rows.append({"family": name, "sub": sub, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            continue
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        missing = [key for key in PAYLOAD_KEYS if key not in payload]
        rows.append(
            {
                "family": name,
                "sub": sub,
                "ok": bool(payload.get("ok")),
                "shape_ok": not missing,
                "missing": missing,
                "elapsed_ms": elapsed,
                "conclusion": str(payload.get("conclusion") or "")[:120],
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dah.kit.check", description="DAH Kit 注册表自检")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--smoke", action="store_true", help="每个家族默认子命令空参冒烟")
    parser.add_argument("--caps", action="store_true", help="打印 capability 行")
    parsed = parser.parse_args(argv)

    problems = validate()
    notes = warnings()
    rows = smoke() if parsed.smoke else []
    shape_bad = [row for row in rows if not row.get("shape_ok", True)]
    report = {
        "ok": not problems and not shape_bad,
        "stats": stats(),
        "problems": problems,
        "warnings": notes,
        "smoke": rows,
        "capability": capability_lines() if parsed.caps else [],
    }

    if parsed.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        info = report["stats"]
        print(f"DAH Kit 注册表：{info['families']} 个家族 / {info['subs']} 个子命令 / {info['keywords']} 个路由关键词")
        if info["missing"]:
            print("· 未落地：" + "、".join(item.split("（")[0] for item in info["missing"]))
        if problems:
            print(f"· 错误 {len(problems)} 条：")
            for item in problems:
                print(f"  ✗ {item}")
        else:
            print("· SPEC 校验：通过")
        for item in notes:
            print(f"  ! {item}")
        if rows:
            print("· 空参冒烟：")
            for row in rows:
                mark = "ok" if row.get("ok") else "fail"
                print(f"  {row['family']}({row['sub']}) {mark} {row.get('elapsed_ms', '?')}ms：{row.get('conclusion', '')}")
        if parsed.caps:
            print("· capability：")
            for line in report["capability"]:
                print(f"  {line}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
