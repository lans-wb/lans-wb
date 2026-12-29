"""预算内上下文打包 + 保真基准（OWNED BY teammate: context）。

接口：
    pack(store, queries: list[str], *, budget_chars=4000, must_keep_ids=None, turn=0) -> PackResult
    pack_facts(facts: list[ContextFact], *, budget_chars=4000, queries=None) -> PackResult
    render(facts: list[ContextFact]) -> str        # 带 [C1] citation 编号的紧凑文本
    fidelity_bench(*, turns=30, budget_chars=2000, seed=7) -> dict

打包规则（确定性）：
1. 分层：priority **0 必带 → 1 策略/约束 → 2 参数/路径/数字 → 3 其它**（数字越小越重要，
   预算紧张时从 3 往上裁；0 号永不裁掉）；
2. 同层排序：相关度升权（queries 命中）> turn 新 > 原始顺序；
3. 去重：同 (kind, key, value) 只留最新/更高优先级的一条；同节同文本再合并一次；
4. 预算：按保守字符成本累加，超预算丢低优先级（must-keep 不被挤掉），最后按真实
   render 长度兜底裁剪；记录 included / dropped；
5. render 输出结构化小节（## 硬约束 / ## 决策 / ## 坑 / ## 参数 / ## 其它），每行 `[C1] kind: text`；
   未知 kind 不会直接进「其它」，先按文本嗅探（约束词/坑词/决策词/路径数字）归类再兜底。

fidelity_bench（本模块验收核心）：
- 程序生成 N 轮（默认 60）合成“项目对话”，每轮 4 句：1 个关键事实句（路径/数字/决策/
  约束/参数/未决 轮转）+ 3 句无关铺垫，总文本 >= 12000 字符（约 6 倍压缩），预算 2000；
- 对比三种策略：naive_head（保留前 X 字）、naive_tail（保留后 X 字）、dah_pack（结构化打包）；
- 指标：key_fact_recall / number_recall / decision_recall / chars_used；
- 目标：dah_pack key_fact_recall >= 0.95 且同预算下显著优于 naive；
- 固定 seed，结果完全确定可复现（返回不含任何耗时/随机 id）。
"""

from __future__ import annotations

import random
import re
from typing import Iterable, Sequence

from ..schemas import ContextFact, PackResult
from ..util import clip, normalize_space, token_estimate
from .extract import extract_facts

# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
_SECTION_ORDER = ("硬约束", "决策", "坑", "参数", "其它")
_SECTION_OF_KIND = {
    "constraint": "硬约束",
    "must": "硬约束",
    "decision": "决策",
    "conclusion": "决策",
    # 坑必须单独成节：修 bug 时最不能丢的就是「哪里踩过坑、根因是什么」，
    # 以前这类 kind 不认就直接落进「其它」，预算一紧最先被裁掉。
    "pitfall": "坑",
    "bug": "坑",
    "error": "坑",
    "risk": "坑",
    "lesson": "坑",
    "workaround": "坑",
    "param": "参数",
    "path": "参数",
    "number": "参数",
    "open": "其它",
    "fact": "其它",
    "evidence": "其它",
}
#: 未知 kind 的兜底：按文本内容嗅探分类，避免「有信息量但不认识 kind」被当噪声先裁掉
_SNIFF_RULES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("硬约束", re.compile(r"(必须|禁止|不得|一律|不允许|\bmust\b|\bnever\b|mandatory)", re.I)),
    ("坑", re.compile(r"(踩坑|坑：|根因|陷阱|注意不|不要用|\bbug\b|pitfall|caveat|workaround|regression)", re.I)),
    ("决策", re.compile(r"(决定|采用|改用|方案|结论|\bdecided\b|\bchose\b|\binstead of\b|approach)", re.I)),
    ("参数", re.compile(r"(\d+\.\d+|\d{2,}|\.(?:py|ts|js|md|json|so|apk|dex|arsc)\b|[A-Za-z]:\\|=\s*\S+)", re.I)),
)
#: citation 前缀预留宽度（"[C1234] " 约 8 字符，保守估计保证不超预算）
_CITE_ALLOWANCE = 8
_MAX_FACT_TEXT = 240


def _section_of(fact: ContextFact) -> str:
    known = _SECTION_OF_KIND.get(fact.kind)
    if known:
        return known
    text = _fact_text(fact)
    for section, pattern in _SNIFF_RULES:
        if pattern.search(text):
            return section
    return "其它"


def _fact_text(fact: ContextFact) -> str:
    """事实的展示文本：优先 text，其次 key=value / value。"""
    text = normalize_space(fact.text)
    if not text:
        if fact.key:
            text = normalize_space(f"{fact.key}={fact.value}") if fact.value else normalize_space(fact.key)
        else:
            text = normalize_space(fact.value)
    return clip(text, _MAX_FACT_TEXT)


def render(facts: Sequence[ContextFact]) -> str:
    """把事实列表渲染成带 [C1] citation 的小节文本（组内保持入参顺序）。"""
    buckets: dict[str, list[ContextFact]] = {name: [] for name in _SECTION_ORDER}
    for fact in facts or []:
        buckets[_section_of(fact)].append(fact)
    lines: list[str] = []
    citation = 0
    for section in _SECTION_ORDER:
        items = buckets[section]
        if not items:
            continue
        lines.append(f"## {section}")
        for fact in items:
            citation += 1
            lines.append(f"[C{citation}] {fact.kind}: {_fact_text(fact)}")
    return "\n".join(lines)


def _rendered_sections(facts: Sequence[ContextFact]) -> list[str]:
    present = {_section_of(fact) for fact in facts or []}
    return [name for name in _SECTION_ORDER if name in present]


# ---------------------------------------------------------------------------
# 打包内部实现
# ---------------------------------------------------------------------------
def _dedupe(facts: Sequence[ContextFact]) -> list[ContextFact]:
    """同 (kind, key, value) 去重：保留更高优先级 / 更新 turn 的一条，位置稳定。"""
    positions: dict[tuple[str, str, str], int] = {}
    kept: list[ContextFact] = []
    for fact in facts:
        signature = (
            fact.kind,
            normalize_space(fact.key).lower(),
            normalize_space(fact.value).lower(),
        )
        index = positions.get(signature)
        if index is None:
            positions[signature] = len(kept)
            kept.append(fact)
            continue
        current = kept[index]
        better = fact.priority < current.priority or (
            fact.priority == current.priority and fact.turn >= current.turn
        )
        if better:
            kept[index] = fact
    return kept


def _dedupe_text(facts: Sequence[ContextFact]) -> list[ContextFact]:
    """同小节内文本完全相同的事实只留一条（避免同一句被多类规则重复渲染）。"""
    positions: dict[tuple[str, str], int] = {}
    kept: list[ContextFact] = []
    for fact in facts:
        signature = (_section_of(fact), normalize_space(fact.text).lower())
        index = positions.get(signature)
        if index is None:
            positions[signature] = len(kept)
            kept.append(fact)
            continue
        current = kept[index]
        if fact.priority < current.priority:
            kept[index] = fact
    return kept


def _relevance(fact: ContextFact, queries: Sequence[str]) -> int:
    """queries 命中程度（确定性字符串匹配；命中越多分越高）。"""
    if not queries:
        return 0
    haystack = f"{fact.kind} {fact.key} {fact.value} {fact.text}".lower()
    score = 0
    for query in queries:
        normalized = normalize_space(query).lower()
        if not normalized:
            continue
        if normalized in haystack:
            score += 3
        else:
            for term in normalized.split():
                if term and term in haystack:
                    score += 1
    return score


def _estimate_cost(fact: ContextFact, new_section: bool) -> int:
    """保守估计一条事实的字符成本（citation 前缀按上限算，保证不超预算）。"""
    cost = _CITE_ALLOWANCE + len(fact.kind) + 2 + len(_fact_text(fact)) + 1
    if new_section:
        cost += len("## ") + len(_section_of(fact)) + 1
    return cost


def _pack_core(
    facts: Iterable[ContextFact],
    *,
    budget_chars: int,
    queries: Sequence[str] | None,
    must_keep_ids: Sequence[str] | None,
) -> PackResult:
    budget = max(0, int(budget_chars))
    candidates = [fact for fact in facts if isinstance(fact, ContextFact)]
    candidates = _dedupe(candidates)
    candidates = _dedupe_text(candidates)
    query_list = [normalize_space(query) for query in (queries or []) if normalize_space(query)]
    must_ids = {str(item) for item in (must_keep_ids or [])}

    ranked = sorted(
        enumerate(candidates),
        key=lambda pair: (
            0 if pair[1].fact_id in must_ids else pair[1].priority,
            -_relevance(pair[1], query_list),
            -pair[1].turn,
            pair[0],
        ),
    )

    selected_entries: list[tuple[int, ContextFact]] = []
    used = 0
    sections_used: set[str] = set()
    for position, fact in ranked:
        is_must = fact.fact_id in must_ids
        section = _section_of(fact)
        cost = _estimate_cost(fact, section not in sections_used)
        if not is_must and used + cost > budget:
            continue  # 预算裁掉：最终统一由 candidates - selected 计算 dropped
        selected_entries.append((position, fact))
        used += cost
        sections_used.add(section)

    selected = [fact for _, fact in selected_entries]
    text = render(selected)
    # 真实长度兜底：估算按上限算，理论上不会超；真超了就从尾部丢非 must-keep
    while len(text) > budget:
        remove_at = None
        for position in range(len(selected_entries) - 1, -1, -1):
            if selected_entries[position][1].fact_id not in must_ids:
                remove_at = position
                break
        if remove_at is None:
            break
        selected_entries.pop(remove_at)
        selected = [fact for _, fact in selected_entries]
        text = render(selected)

    # 口径：included + dropped 恰好覆盖全部候选（去重后参与排序的事实）。
    # 这里用“候选位置”而不是 fact_id 做记账：调用方批量构造的 ContextFact 可能
    # 因 schemas.short_id 同纳秒碰撞而共享 id，用 id 集合会漏算。
    selected_positions = {position for position, _ in selected_entries}
    included_ids = [fact.fact_id for _, fact in selected_entries]
    dropped_ids = [
        fact.fact_id
        for index, fact in enumerate(candidates)
        if index not in selected_positions
    ]
    return PackResult(
        text=text,
        facts_included=included_ids,
        facts_dropped=dropped_ids,
        chars=len(text),
        token_estimate=token_estimate(text),
        budget_chars=budget,
        sections=_rendered_sections(selected),
    )


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def pack(
    store,
    queries: Sequence[str] | None = None,
    *,
    budget_chars: int = 4000,
    must_keep_ids: Sequence[str] | None = None,
    turn: int = 0,
) -> PackResult:
    """从 ContextStore（或任何提供 all_facts/get 的对象）取事实并打包。"""
    facts = list(store.all_facts(active_only=True))
    known = {fact.fact_id for fact in facts}
    for fact_id in must_keep_ids or []:
        if str(fact_id) in known:
            continue
        fact = store.get(str(fact_id))
        if fact is not None:
            facts.append(fact)
            known.add(fact.fact_id)
    return _pack_core(
        facts,
        budget_chars=budget_chars,
        queries=queries,
        must_keep_ids=must_keep_ids,
    )


def pack_facts(
    facts: Sequence[ContextFact],
    *,
    budget_chars: int = 4000,
    queries: Sequence[str] | None = None,
) -> PackResult:
    """对一批 ContextFact 直接打包（不依赖 store）。"""
    return _pack_core(
        list(facts or []),
        budget_chars=budget_chars,
        queries=queries,
        must_keep_ids=None,
    )


# ---------------------------------------------------------------------------
# 保真基准（fidelity bench）
# ---------------------------------------------------------------------------
_CONSTRAINT_OBJECTS = (
    "标准库",
    "JSONL 追加写",
    "原子写入",
    "UTF-8 编码",
    "无外部依赖",
    "预算内打包",
    "中文子串可检索",
    "确定性输出",
    "单进程运行",
    "零网络调用",
)
_DECISION_TECHS = (
    "sqlite3",
    "dataclasses",
    "argparse",
    "jsonl",
    "pathlib",
    "trigram 分词",
    "bm25 排序",
    "instr 兜底",
    "budget 裁剪",
    "trigram tokenizer",
)
_OPEN_ITEMS = (
    "缓存策略",
    "超时阈值",
    "并发模型",
    "错误码规范",
    "日志轮转",
    "配置格式",
    "重试策略",
    "权限模型",
    "审计字段",
    "迁移方案",
    "压缩算法",
    "分词粒度",
)
#: 铺垫句：长句模拟真实长对话，且必须不含数字/单位/路径/约束词/决策词/未决词/问号，
#: 避免铺垫内容污染关键事实（否则基准的“噪声”就不纯粹了）
_BENCH_FILLERS = (
    "这一段主要说明背景与来龙去脉，读起来可以快一些，不必逐字推敲其中的每个细节，也不必在意当时措辞是否严谨，大概了解方向就可以继续往下推进。",
    "前面的讨论先记在账本里备用，等后面需要回看的时候再翻出来对照一遍，避免前后说法不一致，也方便交接给其他同事继续接手处理。",
    "我们先把节奏放慢一些，沿着同样的推进方式逐步往下展开，遇到不清楚的地方直接追问就可以，没有必要在枝节问题上反复纠缠下去。",
    "这几句只是补充说明，用来模拟真实对话里常见的铺垫信息，本身不含任何关键结论，也不会影响后续那些具体的安排和判断结果。",
    "聊到这里的上下文已经比较长了，后面还有很多轮对话需要处理，因此在记录方式上要格外留意，避免信息过度堆叠在一起难以梳理。",
    "继续往下走，顺着同样的推进节奏，把剩下的部分一点一点补齐就可以了，没有必要在已经过去的内容上反复回头修改和补充。",
    "这里补充一点背景，便于后面理解整体脉络，也让整段讨论显得自然一些，不会影响最终要达成的那些具体结论和后续工作安排。",
    "先记录一下讨论过程，方便以后回看当时是怎么一步一步走到现在这个阶段的，也方便其他同事接手之后继续往下推进和补充。",
    "上面的内容属于过程记录，可以略过不看，真正重要的内容会在后面单独标注清楚，不需要把全部文字都逐字记住并且反复核对。",
    "整体思路是连贯的，逐段往下展开就行，遇到需要核对的地方会单独标记出来，不会把这些问题和正文内容混在一起同时处理。",
    "这一段没有额外的信息量，只是把对话的上下文连贯起来，方便整体阅读，也让后面的推进显得更顺理成章一些并且容易理解。",
    "当时讨论的次序大致就是这样，中间有一些来回，但总体方向并没有发生变化，最后仍然能够收拢到一致的处理方式和执行标准上。",
    "把这些过程信息堆在一起会显得很长，实际有用的内容只占其中一小部分，因此整理的时候要按重要程度分层存放并且做好标记。",
    "类似的铺垫在真实对话里很常见，阅读的时候跳过就可以，不会影响你对整体判断的理解，也不会造成任何信息缺失或者误读。",
)
_BENCH_KIND_CYCLE = ("constraint", "decision", "number", "param", "path", "open")
#: 每轮 3 句铺垫 + 1 句关键事实句 = 4 句
_BENCH_FILLERS_PER_TURN = 3
#: 默认 60 轮：约 60 * 4 句，transcript >= 12000 字符（相对 2000 预算约 6 倍压缩）
_BENCH_DEFAULT_TURNS = 60


def _bench_corpus(turns: int, seed: int) -> tuple[str, list[str], list[dict]]:
    """生成确定性合成对话：返回 (完整文本, 每轮文本, 关键事实清单)。"""
    rng = random.Random(seed)
    counters: dict[str, int] = {}
    turn_texts: list[str] = []
    key_facts: list[dict] = []
    for index in range(max(0, int(turns))):
        kind = _BENCH_KIND_CYCLE[index % len(_BENCH_KIND_CYCLE)]
        position = counters.get(kind, 0)
        counters[kind] = position + 1
        if kind == "constraint":
            obj = _CONSTRAINT_OBJECTS[position % len(_CONSTRAINT_OBJECTS)]
            sentence = f"必须使用{obj}。"
            key_facts.append({"kind": kind, "needle": f"必须使用{obj}"})
        elif kind == "decision":
            tech = _DECISION_TECHS[position % len(_DECISION_TECHS)]
            sentence = f"决定采用{tech}方案。"
            key_facts.append({"kind": kind, "needle": f"决定采用{tech}"})
        elif kind == "number":
            amount = 12 + position * 3
            sentence = f"项目预算 {amount} 万。"
            key_facts.append({"kind": kind, "needle": f"{amount}万"})
        elif kind == "param":
            value = 1000 + position * 500
            sentence = f"参数 budget_chars={value}。"
            key_facts.append({"kind": kind, "needle": f"budget_chars={value}"})
        elif kind == "path":
            path = f"data/round_{position}/out.json"
            sentence = f"结果写入 {path}。"
            key_facts.append({"kind": kind, "needle": path})
        else:
            item = _OPEN_ITEMS[position % len(_OPEN_ITEMS)]
            sentence = f"待定：{item}。"
            key_facts.append({"kind": kind, "needle": item})
        fillers = [rng.choice(_BENCH_FILLERS) for _ in range(_BENCH_FILLERS_PER_TURN)]
        turn_texts.append(" ".join([sentence, *fillers]))
    transcript = "\n".join(
        f"第{index + 1}轮 用户：{text}" for index, text in enumerate(turn_texts)
    )
    return transcript, turn_texts, key_facts


def _squash(text: str) -> str:
    """去掉所有空白后比较（跨策略时空格/换行不一致，不能因此漏判）。"""
    return re.sub(r"\s+", "", text or "")


def _recall(needles: Sequence[str], text: str) -> float:
    if not needles:
        return 1.0
    haystack = _squash(text)
    hits = sum(1 for needle in needles if _squash(needle) in haystack)
    return round(hits / len(needles), 4)


def _strategy_metrics(needles: Sequence[str], numbers: Sequence[str], decisions: Sequence[str], text: str) -> dict:
    return {
        "chars_used": len(text),
        "key_fact_recall": _recall(needles, text),
        "number_recall": _recall(numbers, text),
        "decision_recall": _recall(decisions, text),
    }


def fidelity_bench(
    *, turns: int = _BENCH_DEFAULT_TURNS, budget_chars: int = 2000, seed: int = 7
) -> dict:
    """合成 N 轮项目对话，对比 naive_head / naive_tail / dah_pack 的关键事实保真率。

    返回 dict（完全确定性：固定 seed，指标不含时间/随机 id）：
        turns / budget_chars / seed / transcript_chars / key_facts
        facts_extracted（原始抽取条数）/ facts_candidates（去重后参与排序条数）
        facts_included / facts_dropped（included + dropped == candidates）
        strategies: {naive_head, naive_tail, dah_pack}
        dah_pack / naive_head / naive_tail: 同 strategies 内的指标
        delta_key_fact_recall_vs_naive_tail / target_met / ok
    """
    turns = max(0, int(turns))
    budget = max(1, int(budget_chars))
    transcript, turn_texts, key_facts = _bench_corpus(turns, int(seed))
    needles = [item["needle"] for item in key_facts]
    numbers = [item["needle"] for item in key_facts if item["kind"] == "number"]
    decisions = [item["needle"] for item in key_facts if item["kind"] == "decision"]

    # 1) naive_head：只保留开头预算长度的文本
    naive_head_text = transcript[:budget]
    # 2) naive_tail：只保留结尾预算长度的文本
    naive_tail_text = transcript[-budget:] if len(transcript) > budget else transcript
    # 3) dah_pack：先确定性抽取全部事实，再按优先级+预算打包
    facts: list[ContextFact] = []
    for turn_index, turn_text in enumerate(turn_texts):
        facts.extend(extract_facts(turn_text, turn=turn_index, source="user"))
    candidates = _dedupe_text(_dedupe(facts))
    pack_result = pack_facts(candidates, budget_chars=budget)

    metrics = {
        "naive_head": _strategy_metrics(needles, numbers, decisions, naive_head_text),
        "naive_tail": _strategy_metrics(needles, numbers, decisions, naive_tail_text),
        "dah_pack": _strategy_metrics(needles, numbers, decisions, pack_result.text),
    }
    delta = round(
        metrics["dah_pack"]["key_fact_recall"] - metrics["naive_tail"]["key_fact_recall"], 4
    )
    target_met = (
        metrics["dah_pack"]["key_fact_recall"] >= 0.95
        and delta > 0.15
    )
    return {
        "ok": target_met,
        "turns": turns,
        "budget_chars": budget,
        "seed": int(seed),
        "transcript_chars": len(transcript),
        "compression_ratio": round(len(transcript) / budget, 2),
        "key_facts": len(key_facts),
        "facts_extracted": len(facts),
        "facts_candidates": len(candidates),
        "facts_included": len(pack_result.facts_included),
        "facts_dropped": len(pack_result.facts_dropped),
        "coverage_ok": len(pack_result.facts_included) + len(pack_result.facts_dropped)
        == len(candidates),
        "strategies": metrics,
        "dah_pack": metrics["dah_pack"],
        "naive_head": metrics["naive_head"],
        "naive_tail": metrics["naive_tail"],
        "delta_key_fact_recall_vs_naive_tail": delta,
        "target_met": target_met,
    }


__all__ = [
    "pack",
    "pack_facts",
    "render",
    "fidelity_bench",
]
