"""上下文节约工具的 token 基准：证明 context 家族真能省 token，且压缩后内容仍然可用。

为什么需要这个基准
------------------
用户的要求是「把 DAH 里节约 token 的小工具都用起来」，不是「多几个命令」。所以必须回答两个问题：

1. **省多少**：一轮真实工作的素材（长路径、长命令行、多行输出）经过 `context(pack)` 之后，
   模型实际看到的 token 数是多少，压缩率多少。
2. **有没有降质量**：压缩块里决策/未决、证据（退出码、通过数）、坑，是不是还在。
   只省 token 但把关键信息丢掉，等于把成本转嫁到下一轮。

测量口径
--------
- 一律走 `dah.toolgroup.dispatch()`（模型真实路径，含预算裁剪），不直接调底层函数。
- token 用 `toolgroup.est_tokens()`，与 schema 预算同一口径。
- 每次运行在临时 workspace 里建独立账本，跑完删除，不污染项目 `data/`。

用法
----
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_context.py
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_context.py --json
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dah import toolgroup  # noqa: E402

# 一轮真实工作的素材：故意写得像真实产出（长绝对路径、长命令、多行输出、决策句、坑）
ROUND_MATERIAL: list[dict[str, str]] = [
    {"kind": "decision", "priority": 3, "text": "决定：ELF 的 VA 映射统一走 PT_LOAD 段表，不再让脚本硬编码 off = va - 0x4000"},
    {"kind": "constraint", "priority": 3, "text": "必须：新增能力只做已有 action 的子命令，不新增顶层 action，否则 schema 会突破 400 token 预算"},
    {"kind": "decision", "priority": 3, "text": "未决：ARSC 是否支持新增资源条目，等用户确认再动"},
    {"kind": "fact", "priority": 2, "text": "证据：<slm2-root>\\.venv\\Scripts\\python.exe -m pytest tests -q 退出码 0，1604 passed"},
    {"kind": "fact", "priority": 2, "text": "证据：python scripts\\bench_kit.py 92 次调用 ok_rate 1.0000，tokens 中位 79.0、p95 150.0"},
    {"kind": "pitfall", "priority": 2, "text": "坑：DEX 的 encoded_method.method_idx_diff 是同一列表内相对前一元素的差，四个列表各自从 0 累加，跨列表累加会得到越界下标"},
    {"kind": "pitfall", "priority": 2, "text": "坑：pytest --tb=short 的帧格式是 calc.py:8: in average，不是标准 traceback 的 File \"x.py\", line 8，必须单独解析"},
    {"kind": "fact", "priority": 1, "text": "改动：<repo-root>\\dah\\apk\\dex.py 新增 430 行，方法索引重写"},
    {"kind": "fact", "priority": 1, "text": "改动：<repo-root>\\dah\\search\\rank.py:118 调整了 repo-root 惩罚系数 0.35"},
    {"kind": "fact", "priority": 1, "text": "改动：<repo-root>\\dah\\toolgroup.py:1444 让 context(pack) 返回压缩块正文"},
    {"kind": "fact", "priority": 1, "text": "上下文：真实测试样本 <sample-apk-dir>\\2\\apk\\FoliaMobile-v0.7.26.apk 88,839,421 字节 / 8429 条目"},
    {"kind": "fact", "priority": 1, "text": "事实：SearXNG 在 http://127.0.0.1:8888/search?format=json，keep_only 为 bing、360search、mdn、microsoft learn、arxiv、github"},
    {"kind": "fact", "priority": 1, "text": "证据：python -m dah.kit.check --smoke exit 0，schema 1136 字符 / 399 tokens / 31 actions"},
    {"kind": "fact", "priority": 1, "text": "环境：本机只有 Java 17，没有 apktool/aapt/zipalign/apksigner/adb/7z/rg，所以解包与签名都得自己实现"},
    {"kind": "fact", "priority": 1, "text": "事实：Python 解释器 <slm2-root>\\.venv\\Scripts\\python.exe 版本 3.12.3，已装 cryptography 50.0.2、zstandard、yaml、lxml"},
    {"kind": "fact", "priority": 1, "text": "证据：pytest tests\\test_apk_elf.py -q 收集到 26 个用例"},
    {"kind": "fact", "priority": 1, "text": "改动：<user-home>\\.dsh\\AGENTS.md 第 10 节新增省 token 纪律"},
    {"kind": "fact", "priority": 1, "text": "上下文：历史失败用例 rust borrow checker、docker compose healthcheck、python zstandard stream_reader 现已命中正确答案"},
    {"kind": "fact", "priority": 1, "text": "事实：搜索接口实测延迟 stackexchange 912ms、github_repos 3.3s、npm 1.1s、arxiv 10.9s"},
    {"kind": "fact", "priority": 1, "text": "TODO：code lint 的 backend 字段要在没装外部 linter 时明确写 backend=ast"},
]

# 压缩块丢不起的内容，按严重程度分两档：
# - ALWAYS：硬约束/决策/坑 —— 丢了等于把这一轮的结论和踩过的坑扔了，预算 >=600 时不许缺
# - NICE：证据（退出码/通过数）—— 预算紧时按设计让位给决策，预算 >=1200 时必须回来
ALWAYS_KEEP = ["PT_LOAD", "400 token", "未决", "method_idx_diff", "tb=short"]
NICE_KEEP = ["退出码 0", "1604 passed"]

#: priority 的真实口径：**0 最要紧（必带），3 最不重要**（见 dah/context/packer.py 打包规则第 1 条）。
#: 上面素材故意写成「越靠前越关键」，这里按 kind 统一折算，避免手写 priority 数字时把方向写反
#: —— 写反的后果是压缩时先裁掉决策和坑，只剩无关紧要的改动清单。
_DEFAULT_PRIORITY = {
    "constraint": 0,
    "decision": 1,
    "pitfall": 1,
    "open": 1,
    "evidence": 2,
    "fact": 2,
}


def _facts_payload() -> list[dict]:
    """按 kind 折算 priority 后的事实列表。"""
    return [{**item, "priority": _DEFAULT_PRIORITY.get(item["kind"], 2)} for item in ROUND_MATERIAL]


def _call(action: str, params: dict, budget: int = 600) -> tuple[str, float]:
    """走 dispatch（模型真实路径），返回模型看到的文本与耗时。"""
    started = time.perf_counter()
    result = toolgroup.dispatch({"action": action, "params": params, "budget_tokens": budget})
    elapsed = (time.perf_counter() - started) * 1000.0
    return str(result.get("text") or ""), elapsed


def _raw_tokens() -> int:
    """不做任何压缩时，这些素材占多少 token（假设原样贴进上下文）。"""
    joined = "\n".join(item["text"] for item in ROUND_MATERIAL)
    return toolgroup.est_tokens(joined)


def _content_text(text: str) -> str:
    """从 dispatch 的单块文本里剥出「压缩块正文」（关键：下面那组 · 行）。

    为什么要剥：DAH 的返回有一层固定信封（首行/结论/证据/下一步/log）。信封是每次调用都要付的
    固定成本，把它算进「压缩率」会让小素材的压缩率虚高（看起来压不动，其实正文早就压了）。
    """
    lines = [line[2:] for line in text.splitlines() if line.startswith("· ")]
    return "\n".join(lines)


def run(workspace: Path) -> dict:
    """跑一轮完整往返：add → stats → search → pack，逐步量 token。"""
    steps: list[dict] = []
    raw_tokens = _raw_tokens()

    # ① 记账：把素材写进账本（这一步本身模型只该看到一行摘要）
    text_add, ms_add = _call(
        "context",
        {"sub": "add", "workspace": str(workspace), "facts": _facts_payload()},
    )
    steps.append({"step": "add", "tokens": toolgroup.est_tokens(text_add), "latency_ms": round(ms_add, 1), "text": text_add})

    # ② stats：确认账本规模
    text_stats, ms_stats = _call("context", {"sub": "stats", "workspace": str(workspace)})
    steps.append({"step": "stats", "tokens": toolgroup.est_tokens(text_stats), "latency_ms": round(ms_stats, 1), "text": text_stats})

    # ③ search：定点捞一条细节（比整块 pack 更省）
    text_search, ms_search = _call(
        "context", {"sub": "search", "workspace": str(workspace), "query": "method_idx_diff", "limit": 3}
    )
    steps.append({"step": "search", "tokens": toolgroup.est_tokens(text_search), "latency_ms": round(ms_search, 1), "text": text_search})

    # ④ pack：压缩块（用户要求的「每轮压缩一次」）
    packs: dict[str, dict] = {}
    for budget_chars in (300, 600, 1200):
        text_pack, ms_pack = _call(
            "context",
            {"sub": "pack", "workspace": str(workspace), "budget_chars": budget_chars, "limit": 20},
        )
        tokens = toolgroup.est_tokens(text_pack)
        content_tokens = toolgroup.est_tokens(_content_text(text_pack))
        packs[str(budget_chars)] = {
            "tokens": tokens,
            "content_tokens": content_tokens,
            "envelope_tokens": tokens - content_tokens,
            "latency_ms": round(ms_pack, 1),
            "ratio": round(content_tokens / raw_tokens, 4) if raw_tokens else 0.0,
            "kept": [item for item in ALWAYS_KEEP if item in text_pack],
            "nice_kept": [item for item in NICE_KEEP if item in text_pack],
            "missing": [item for item in ALWAYS_KEEP if item not in text_pack],
            "nice_missing": [item for item in NICE_KEEP if item not in text_pack],
            "text": text_pack,
        }

    # ⑤ resume：下一轮开头一次性恢复（模拟上下文被压缩后重启）
    text_resume, ms_resume = _call("context", {"sub": "resume", "workspace": str(workspace), "budget_chars": 1200})
    steps.append({"step": "resume", "tokens": toolgroup.est_tokens(text_resume), "latency_ms": round(ms_resume, 1), "text": text_resume})

    # ⑥ round：把本轮压成「可粘贴块」（用户要求的「每做完一轮压缩一次」）
    text_round, ms_round = _call(
        "context",
        {
            "sub": "round",
            "round_no": 7,
            "workspace": str(workspace),
            "facts": _facts_payload(),
            "budget_chars": 600,
        },
    )
    round_content = _content_text(text_round)
    round_info = {
        "tokens": toolgroup.est_tokens(text_round),
        "content_tokens": toolgroup.est_tokens(round_content),
        "latency_ms": round(ms_round, 1),
        "ratio": round(toolgroup.est_tokens(round_content) / raw_tokens, 4) if raw_tokens else 0.0,
        "kept": [item for item in ALWAYS_KEEP if item in text_round],
        "missing": [item for item in ALWAYS_KEEP if item not in text_round],
        "text": text_round,
    }

    return {
        "raw_tokens": raw_tokens,
        "raw_chars": sum(len(item["text"]) for item in ROUND_MATERIAL),
        "facts": len(ROUND_MATERIAL),
        "steps": steps,
        "packs": packs,
        "round": round_info,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="DAH 上下文节约工具 token 基准")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--keep", action="store_true", help="保留临时工作区便于排查")
    args = parser.parse_args()

    workspace = Path(tempfile.mkdtemp(prefix="dah-ctx-bench-"))
    try:
        report = run(workspace)
    finally:
        if not args.keep:
            shutil.rmtree(workspace, ignore_errors=True)
        else:
            print(f"临时工作区保留在：{workspace}")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("=" * 74)
    print("DAH 上下文节约工具 token 基准")
    print("=" * 74)
    print(f"素材：{report['facts']} 条 / {report['raw_chars']} 字符 → 原样粘贴 {report['raw_tokens']} tokens")
    print()
    print(f"{'步骤':<10} {'tokens':>8} {'耗时ms':>9}  说明")
    print("-" * 74)
    explain = {
        "add": "记账（模型只看到一行摘要）",
        "stats": "账本规模",
        "search": "定点捞一条细节",
        "resume": "下一轮一次性恢复",
    }
    for step in report["steps"]:
        print(f"{step['step']:<10} {step['tokens']:>8} {step['latency_ms']:>9}  {explain.get(step['step'], '')}")
    print()
    print("压缩块（context pack）按预算的表现：")
    print(f"{'budget_chars':<12} {'正文tokens':>10} {'压缩率':>7} {'信封':>6} {'总tokens':>9} {'耗时ms':>7}  关键信息")
    print("-" * 84)
    for budget_chars, info in report["packs"].items():
        kept = f"决策坑 {len(info['kept'])}/{len(ALWAYS_KEEP)} 证据 {len(info['nice_kept'])}/{len(NICE_KEEP)}"
        print(
            f"{budget_chars:<12} {info['content_tokens']:>10} {info['ratio']:>6.1%} "
            f"{info['envelope_tokens']:>6} {info['tokens']:>9} {info['latency_ms']:>7}  {kept}"
        )
        if info["missing"]:
            print(f"{'':<12} 决策/坑缺失：{'、'.join(info['missing'])}")
    round_info = report["round"]
    print()
    print(
        f"本轮压缩块（context round，round_no=7）：正文 {round_info['content_tokens']} tokens"
        f"（压缩率 {round_info['ratio']:.1%}），总 {round_info['tokens']} tokens，"
        f"{round_info['latency_ms']} ms，决策/坑 {len(round_info['kept'])}/{len(ALWAYS_KEEP)}"
    )
    if round_info["missing"]:
        print(f"  决策/坑缺失：{'、'.join(round_info['missing'])}")
    print()
    print("本轮压缩块实际文本：")
    print("-" * 84)
    print(round_info["text"])
    print()
    detail = report["packs"]["600"]
    print("budget_chars=600 的压缩块实际文本（模型看到的就是这些）：")
    print("-" * 84)
    print(detail["text"])

    # 判定标准（两条都必须满足，否则算「省了 token 但降了质量」）：
    #   ① 正文压缩到原始素材的 60% 以内    ② 决策/坑一条不丢
    # 证据（退出码/通过数）在 600 预算下允许让位，1200 预算下必须回来。
    best = report["packs"]["600"]
    wide = report["packs"]["1200"]
    ok_ratio = best["ratio"] < 0.60
    ok_quality = not best["missing"]
    ok_evidence = not wide["nice_missing"]
    ok_round = (not round_info["missing"]) and round_info["ratio"] < 0.60
    print()
    print(
        f"结论：正文压缩率 {best['ratio']:.1%}（要求 <60%：{'达标' if ok_ratio else '未达标'}，"
        f"信封固定开销 {best['envelope_tokens']} tokens）；"
        f"决策/坑 {len(best['kept'])}/{len(ALWAYS_KEEP)}（{'无缺失' if ok_quality else '有缺失'}）；"
        f"预算 1200 时证据 {len(wide['nice_kept'])}/{len(NICE_KEEP)}（{'齐全' if ok_evidence else '仍缺'}）；"
        f"round 压缩率 {round_info['ratio']:.1%} 且决策/坑 {len(round_info['kept'])}/{len(ALWAYS_KEEP)}"
        f"（{'达标' if ok_round else '未达标'}）"
    )
    return 0 if (ok_ratio and ok_quality and ok_evidence and ok_round) else 1


if __name__ == "__main__":
    raise SystemExit(main())
