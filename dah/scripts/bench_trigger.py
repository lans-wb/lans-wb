#!/usr/bin/env python3
"""DAH 工具组**路由触发**基准（契约 `data/decode_v1_contract.md` §5，owner: group-bench）。

测什么
------
「DSH 遇到问题时的第一反应该调哪个 action」：内置 **≥30 条中文口语化任务文本 → 期望 action**，
逐条喂给 `dah.toolgroup.classify(task)`，统计 top1 命中率、模糊条目命中率与平均路由耗时。

覆盖面（每类 ≥1）
----------------
排障 / 交付 / 验收 / 检索 / 设计 / 代码 / 计算 / 解包解码 / 乱码 / 加密 / 压缩包 / 哈希 / 壳 / pyc /
经验检索 / 上下文 / 大项目 / 本机键鼠 / 能力边界，另含思考/推理/规格/工具目录/经验沉淀/sidecar/视觉，
以及 **5 条故意模糊**的说法（期望写成"可接受 action 列表"，按 `candidates` 前 3 命中即算命中）。

判定口径
--------
- 普通条目：`classify` 返回的 **top1 action == 期望 action** 才算命中。
- 模糊条目：期望是多个可接受 action，**前 3 个候选里出现任一可接受 action** 就算命中
  （对应 Lead「模糊条目按 candidates 前 3 内命中算命中」）。同时额外报 `strict_top1_accuracy`
  （模糊条目也按 top1 严格算），便于看真实严格水平。
- 阈值：`top1_accuracy ≥ 0.93` 且样本数 ≥ 30 → exit 0；否则 exit 1 并列出全部未命中（**不放宽阈值、不删样本**）。
- 模块未就绪（`dah.toolgroup` 导入失败 / 没有 `classify`）→ 打印「模块未就绪」并 exit 2。

产物
----
`data/bench/trigger.json` + `data/bench/trigger_stdout.txt`，env 快照含
dah 版本、toolgroup 模块 sha256 前 16 位与字节数、action 数、生成时间。

用法
----
    python scripts/bench_trigger.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BENCH_DIR = REPO_ROOT / "data" / "bench"
JSON_PATH = BENCH_DIR / "trigger.json"
STDOUT_PATH = BENCH_DIR / "trigger_stdout.txt"

MIN_SAMPLES = 30
TOP1_THRESHOLD = 0.93
TIMING_ROUNDS = 10  # 路由耗时用多轮取平均，避免单次抖动

os.environ.setdefault("DAH_AUTOCAPTURE", "0")


# ---------------------------------------------------------------------------
# 样本：每条 = (用户说法, 期望 action / 可接受 action 元组, 类别)
# expect 为 tuple 表示"模糊条目"，按前 3 候选命中算命中。
# ---------------------------------------------------------------------------
TRIGGER_CASES: tuple[tuple[str, Any, str], ...] = (
    # ---- 排障 ----
    ("程序一跑就报 KeyError，帮我看看哪里出问题", "diagnose", "排障"),
    ("这个报错日志我看不懂，帮我定位一下原因", "diagnose", "排障"),
    # ---- 交付 ----
    ("帮我把这个需求做成能跑的项目", "deliver", "交付"),
    ("从零帮我把这个待办工具做出来并跑通", "deliver", "交付"),
    # ---- 验收 ----
    ("跑一下门禁看看能不能验收", "verify", "验收"),
    ("这个项目现在什么状态，能通过验收吗", "verify", "验收"),
    # ---- 检索 ----
    ("Python 的 GIL 到底是什么意思", "research", "检索"),
    ("帮我查一下 asyncio 和线程的区别，要带出处", "research", "检索"),
    # ---- 设计 ----
    ("这个后台界面配色太丑，给我一套深色的", "design", "设计"),
    ("给我配一套字体和色板，做数据看板用", "design", "设计"),
    # ---- 代码 ----
    ("读一下 src/app.py 这段代码在干嘛", "code", "代码"),
    ("解释一下这个函数做了什么，参数都是啥", "code", "代码"),
    # ---- 计算 ----
    ("帮我精确算一下 12% 的 300 再加 0.1", "calc", "计算"),
    ("这几笔金额帮我加总一下，别算错小数", "calc", "计算"),
    # ---- 解包解码 / 乱码 / 加密 / 压缩包 / 哈希 / 壳 / pyc ----
    ("这段 base64 帮我解一下是什么内容", "decode", "解包解码"),
    ("这个文件打开全是乱码，看看是什么编码", "decode", "乱码"),
    ("这个文件是不是被加密了，怎么解密", "decode", "加密"),
    ("这个压缩包打不开，里面到底有什么", "decode", "压缩包"),
    ("帮我算一下这个文件的 md5", "decode", "哈希"),
    ("这个 exe 好像加壳了，帮我判断一下", "decode", "壳"),
    ("这个 pyc 是哪个 Python 版本编出来的", "decode", "pyc"),
    ("这段十六进制数据帮我转成文字", "decode", "解包解码"),
    ("这个文件格式未知，帮我看看文件头是什么", "decode", "解包解码"),
    ("这段数据熵很高，是不是被加密或者加壳了", "decode", "加密"),
    ("帮我解一下这段摩斯密码", "decode", "解包解码"),
    ("这段是不是凯撒密码，帮我爆破一下位移", "decode", "解包解码"),
    ("这个 xor 加密的数据能解出来吗", "decode", "加密"),
    ("帮我解析一下这个 jwt，看看 payload 里有什么", "decode", "解包解码"),
    ("这段转义字符帮我还原成正常文字", "decode", "解包解码"),
    # ---- 经验检索 / 经验沉淀 ----
    ("以前好像遇到过类似的导入错误，有经验吗", "recall", "经验检索"),
    ("把这次的经验沉淀到经验库里，下次能查到", "learn", "经验沉淀"),
    # ---- 上下文 ----
    ("上下文快满了，帮我把上下文重建一下", "context", "上下文"),
    # ---- 大项目 ----
    ("这个改动会影响哪些文件", "bigproject", "大项目"),
    # ---- 本机键鼠 / 视觉 ----
    ("帮我截个屏看看当前是什么窗口", "computer", "本机键鼠"),
    ("帮我看看这个截图有没有对齐问题", "vision", "视觉"),
    # ---- 能力边界 / 工具目录 / sidecar ----
    ("你到底能做什么，不能做什么", "capability", "能力边界"),
    ("这个工具怎么用，有哪些 action", "help", "工具目录"),
    ("检查一下本机 sidecar 是不是可用", "bridge", "sidecar"),
    # ---- 思考 / 推理 / 规格 ----
    ("把这个方案一步一步展开讲讲", "think", "思考"),
    ("A 和 B 两个方案选哪个，帮我权衡一下", "reason", "推理"),
    ("帮我写个规格确认书", "spec", "规格"),
    # ---- 故意模糊（多个可接受，按前 3 候选命中算） ----
    ("帮我看看这个文件", ("decode", "code", "diagnose"), "模糊"),
    ("这段数据有点奇怪，处理一下", ("decode", "diagnose", "reason"), "模糊"),
    ("帮我分析一下这个问题", ("diagnose", "reason", "think", "research"), "模糊"),
    ("算一下这个项目大概要多久能做完", ("calc", "bigproject", "deliver"), "模糊"),
    ("这个跑得有点慢，帮我优化一下", ("code", "diagnose", "bigproject"), "模糊"),
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def file_snapshot(path: Path) -> dict[str, Any]:
    """版本 + sha256 前 16 位 + 字节数（与 data/bench 其它脚本同做法）。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {"path": str(path), "exists": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "path": str(path),
        "exists": True,
        "size": len(raw),
        "sha256_16": hashlib.sha256(raw).hexdigest()[:16],
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime)),
    }


def percentile(values: list[float], ratio: float) -> float:
    """最近秩百分位；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 3)


def env_snapshot(toolgroup: Any) -> dict[str, Any]:
    """环境快照：版本 + 模块指纹 + action 清单 + 生成时间。"""
    import platform  # noqa: PLC0415

    snapshot: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "dah_version": "?",
        "toolgroup_path": file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
        "forensic_module": file_snapshot(REPO_ROOT / "dah" / "forensic.py"),
        "actions": [],
        "decode_present": False,
        "autocapture": os.environ.get("DAH_AUTOCAPTURE", ""),
    }
    try:
        import dah  # noqa: PLC0415

        snapshot["dah_version"] = str(getattr(dah, "__version__", "?"))
    except Exception as exc:  # noqa: BLE001
        snapshot["dah_version"] = f"import-error: {type(exc).__name__}"
    actions = [str(item) for item in getattr(toolgroup, "ACTIONS", ())]
    snapshot["actions"] = actions
    snapshot["decode_present"] = "decode" in actions
    return snapshot


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def build_report() -> tuple[dict[str, Any] | None, int]:
    """跑全部路由用例；返回 (报告, 退出码)。模块未就绪返回 (None, 2)。"""
    try:
        import dah.toolgroup as toolgroup  # noqa: PLC0415
        classify = toolgroup.classify  # 契约 §3：路由入口
    except Exception as exc:  # noqa: BLE001
        print(f"[bench_trigger] 模块未就绪：dah.toolgroup.classify 不可用"
              f"（{type(exc).__name__}: {exc}）")
        print("[bench_trigger] 等 toolgroup 实现/更新后再跑；本脚本不改 dah/ 下任何文件。")
        return None, 2

    cases: list[dict[str, Any]] = []
    for text, expect, category in TRIGGER_CASES:
        acceptable = list(expect) if isinstance(expect, tuple) else [str(expect)]
        fuzzy = isinstance(expect, tuple)
        started = time.perf_counter()
        action, score, candidates = classify(text)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        top3 = [{"action": str(item[0]), "score": int(item[1])}
                for item in (candidates or [])[:3] if isinstance(item, (tuple, list)) and len(item) >= 2]
        top3_names = [item["action"] for item in top3]
        got = str(action or "")
        if fuzzy:
            hit = any(item in top3_names for item in acceptable)
            strict = got in acceptable
        else:
            hit = got == acceptable[0]
            strict = hit
        cases.append({
            "text": text,
            "expect": acceptable,
            "got": got,
            "score": int(score or 0),
            "hit": bool(hit),
            "strict_hit": bool(strict),
            "top3": top3,
            "category": category,
            "fuzzy": fuzzy,
            "ms": round(elapsed_ms, 3),
        })

    # 路由耗时：多轮重复取平均（单个 case 只有几十微秒，单次抖动大）
    timing_samples: list[float] = []
    for _ in range(max(1, TIMING_ROUNDS)):
        for text, _expect, _category in TRIGGER_CASES:
            started = time.perf_counter()
            classify(text)
            timing_samples.append((time.perf_counter() - started) * 1000.0)

    total = len(cases)
    hits = sum(1 for row in cases if row["hit"])
    strict_hits = sum(1 for row in cases if row["strict_hit"])
    fuzzy_cases = [row for row in cases if row["fuzzy"]]
    fuzzy_hits = sum(1 for row in fuzzy_cases if row["hit"])
    # 零信号样本：文本里**没有任何** action 关键词（score=0、候选为空）。
    # 这类输入"放弃路由并给引导"其实是对的，但按 Lead 的口径（前 3 候选命中）仍算 miss；
    # 所以单列出来，额外给一个"决策类命中率"，避免把"该弃权"和"路由错"混成一个数。
    zero_signal = [row for row in cases if row["score"] == 0 and not row["top3"]]
    decision_cases = [row for row in cases if row not in zero_signal]
    decision_hits = sum(1 for row in decision_cases if row["hit"])
    category_stats: dict[str, dict[str, int]] = {}
    for row in cases:
        bucket = category_stats.setdefault(row["category"], {"total": 0, "hits": 0})
        bucket["total"] += 1
        bucket["hits"] += 1 if row["hit"] else 0

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "env": env_snapshot(toolgroup),
        "thresholds": {"min_samples": MIN_SAMPLES, "top1_accuracy": TOP1_THRESHOLD},
        "total_cases": total,
        "top1_accuracy": round(hits / total, 4) if total else 0.0,
        "strict_top1_accuracy": round(strict_hits / total, 4) if total else 0.0,
        "fuzzy_cases": len(fuzzy_cases),
        "fuzzy_hit_rate": round(fuzzy_hits / len(fuzzy_cases), 4) if fuzzy_cases else 0.0,
        "zero_signal_cases": len(zero_signal),
        "zero_signal_texts": [row["text"] for row in zero_signal],
        "decision_cases": len(decision_cases),
        "decision_top1_accuracy": (round(decision_hits / len(decision_cases), 4)
                                   if decision_cases else 0.0),
        "avg_routing_ms": round(sum(timing_samples) / len(timing_samples), 4) if timing_samples else 0.0,
        "latency_p50_ms": percentile(timing_samples, 0.5),
        "latency_p95_ms": percentile(timing_samples, 0.95),
        "timing_rounds": TIMING_ROUNDS,
        "categories": dict(sorted(category_stats.items())),
        "cases": cases,
        "misses": [
            {"text": row["text"], "expect": row["expect"], "got": row["got"],
             "score": row["score"], "top3": [item["action"] for item in row["top3"]],
             "category": row["category"], "fuzzy": row["fuzzy"],
             "zero_signal": row in zero_signal}
            for row in cases if not row["hit"]
        ],
    }
    exit_code = 0
    if total < MIN_SAMPLES or report["top1_accuracy"] < TOP1_THRESHOLD:
        exit_code = 1
    return report, exit_code


def render(report: dict[str, Any], exit_code: int) -> str:
    """终端摘要（同时落盘 trigger_stdout.txt）。"""
    env = report["env"]
    lines = [
        "=" * 78,
        "DAH 工具组路由触发基准（trigger）",
        "=" * 78,
        f"版本：dah {env['dah_version']} ｜ Python {env['python']} ｜ {env['platform']}",
        f"被测模块：{env['toolgroup_path'].get('path')} "
        f"{env['toolgroup_path'].get('size')}B / sha256[:16]={env['toolgroup_path'].get('sha256_16')}",
        f"action 数：{len(env['actions'])}（decode {'已注册' if env['decode_present'] else '缺失！'}）",
        f"生成时间：{report['generated_at']} ｜ DAH_AUTOCAPTURE={env['autocapture']}",
        "",
        "按类别：",
    ]
    for category, stat in report["categories"].items():
        lines.append(f"  - {category}: {stat['hits']}/{stat['total']}")
    lines += [
        "",
        f"样本数：{report['total_cases']}（要求 ≥{MIN_SAMPLES}）",
        f"top1 命中率：{report['top1_accuracy']:.4f}（{sum(1 for row in report['cases'] if row['hit'])}"
        f"/{report['total_cases']}，门槛 {TOP1_THRESHOLD}）",
        f"严格 top1（模糊条目也要求 top1）：{report['strict_top1_accuracy']:.4f}",
        f"模糊条目命中率（前 3 候选）：{report['fuzzy_hit_rate']:.4f}"
        f"（{report['fuzzy_cases']} 条模糊样本）",
        f"零信号样本（无任何关键词命中 → 弃权）：{report['zero_signal_cases']} 条"
        + (f" → {report['zero_signal_texts']}" if report["zero_signal_cases"] else ""),
        f"决策类命中率（排除零信号样本）：{report['decision_top1_accuracy']:.4f}"
        f"（{report['decision_cases']} 条）← 反映真实路由水平",
        f"路由耗时：平均 {report['avg_routing_ms']}ms ／ p50 {report['latency_p50_ms']}ms ／ "
        f"p95 {report['latency_p95_ms']}ms（{report['timing_rounds']} 轮 × {report['total_cases']} 条）",
        "",
    ]
    misses = report["misses"]
    if misses:
        lines.append(f"未命中 {len(misses)} 条（如实列出，供你调关键词；脚本未放宽阈值）：")
        for item in misses:
            kind = "模糊" if item["fuzzy"] else "严格"
            lines.append(f"  ✗ [{item['category']}/{kind}] {item['text']}")
            lines.append(f"      期望：{item['expect']}　实际：{item['got']}（score={item['score']}）")
            lines.append(f"      前 3 候选：{item['top3']}")
        lines.append("")
    else:
        lines.append("全部命中 ✅")
        lines.append("")
    lines.append(f"退出码：{exit_code}"
                 + ("（达标）" if exit_code == 0 else "（未达标：见上面未命中项）"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """入口：跑路由基准 → 打印摘要 → 落盘 JSON 与 stdout 摘要。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    report, exit_code = build_report()
    if report is None:
        return exit_code

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    text = render(report, exit_code)
    print(text)
    STDOUT_PATH.write_text(text + "\n", encoding="utf-8")
    print(f"\n[bench_trigger] JSON → {JSON_PATH}", file=sys.stderr)
    print(f"[bench_trigger] stdout → {STDOUT_PATH}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
