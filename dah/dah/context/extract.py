"""确定性关键事实抽取（OWNED BY teammate: context）。

接口：
    extract_facts(text: str, *, turn: int = 0, source: str = "user") -> list[ContextFact]
    extract_key_facts(text: str) -> list[dict]   # 轻量版：{kind,key,value,text,priority}

设计原则：
- 纯正则 + 词典，零随机、零 LLM、零外部依赖；同一段文本内同 (kind, key, value) 合并；
- 中文优先：路径/数字/决策/约束/参数/未决/兜底七类事实；
- 优先级：constraint/decision/open = 1，param/path/number = 2，fact = 3
  （open 与 constraint 同属“必须记住的策略层”，因此定为 1；must-keep 由调用方升 0）。

抽取策略：
1. 位置匹配（path/number/param）先跑，记录字符区间；
2. 句子级匹配（constraint/decision/open）按句子切分，每句每类最多一条，避免噪声爆炸；
3. fact 兜底只对“没有被前三类句子级事实覆盖”的句子生效，保证它是低价值补充；
4. 所有命中按 (priority, 起始位置, kind) 稳定排序，再做同 kind+key+value 去重与按类截断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..schemas import ContextFact
from ..util import clip, normalize_space, stable_hash

#: kind -> 打包优先级（0 由调用方按 must-keep 升权）
FACT_PRIORITIES: dict[str, int] = {
    "constraint": 1,
    "decision": 1,
    "open": 1,
    "param": 2,
    "path": 2,
    "number": 2,
    "fact": 3,
}

#: 单次抽取每类最多保留条数（确定性截断，防噪声）
MAX_PER_KIND: dict[str, int] = {
    "path": 12,
    "number": 10,
    "param": 8,
    "decision": 8,
    "constraint": 8,
    "open": 6,
    "fact": 6,
}

#: 抽取出的固定顺序（用于稳定排序）
_KIND_ORDER = ("constraint", "decision", "open", "param", "path", "number", "fact")

# ---------------------------------------------------------------------------
# 句子切分
# ---------------------------------------------------------------------------
_SENT_SPLIT_RE = re.compile(r"[。！？!?；;\n]")
_CLAUSE_CLIP = 80


def _sentences(text: str) -> list[tuple[int, int]]:
    """把文本切成句子区间列表（不含终止符），确定性。"""
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _SENT_SPLIT_RE.finditer(text):
        end = match.start()
        if end > start:
            spans.append((start, end))
        start = match.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _span_overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    for left, right in spans:
        if start < right and end > left:
            return True
    return False


# ---------------------------------------------------------------------------
# 位置匹配：路径
# ---------------------------------------------------------------------------
_PATH_TAIL = r"A-Za-z0-9_.\-\u3400-\u9fff/"
_EXT_ALT = (
    "pyi|py|jsonl|json|md|txt|toml|yaml|yml|csv|sqlite3|sqlite|ipynb|db|log|ini|"
    "cfg|conf|html|mjs|js|tsx|ts|jsx|go|rs|java|cpp|hpp|c|h|sh|bat|ps1|css|xml|lock|env"
)
_DRIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<path>[A-Za-z]:[\\/][" + _PATH_TAIL + r"\\]+)(?::(?P<line>\d{1,6}))?"
)
_REL_PATH_RE = re.compile(
    r"(?<![\w./\\-])(?P<path>(?:\.{1,2}[\\/])?(?:[\w.\-]+[\\/])*[\w.\-]+\.(?:"
    + _EXT_ALT
    + r"))(?::(?P<line>\d{1,6}))?(?![A-Za-z0-9])"
)


@dataclass(frozen=True)
class _Hit:
    """内部命中（字符区间 + 结构化字段 + 展示文本）。"""

    start: int
    end: int
    kind: str
    key: str
    value: str
    text: str

    @property
    def priority(self) -> int:
        return FACT_PRIORITIES.get(self.kind, 3)


def _norm_path(raw: str, line: str | None) -> str:
    path = normalize_space(raw).replace("\\", "/")
    return f"{path}:{line}" if line else path


def _extract_paths(text: str) -> list[_Hit]:
    hits: list[_Hit] = []
    for pattern in (_DRIVE_PATH_RE, _REL_PATH_RE):
        for match in pattern.finditer(text):
            value = _norm_path(match.group("path"), match.group("line"))
            hits.append(
                _Hit(match.start(), match.end(), "path", "path", value, value)
            )
    # 重叠只保留最长的一条（避免 <local-path>\a\b.py 被相对路径规则切出 a\b.py）
    hits.sort(key=lambda hit: (-(hit.end - hit.start), hit.start))
    kept: list[_Hit] = []
    kept_spans: list[tuple[int, int]] = []
    for hit in hits:
        if _span_overlaps(hit.start, hit.end, kept_spans):
            continue
        kept.append(hit)
        kept_spans.append((hit.start, hit.end))
    kept.sort(key=lambda hit: hit.start)
    return kept


# ---------------------------------------------------------------------------
# 位置匹配：数字（单位/金额/阈值）
# ---------------------------------------------------------------------------
_UNITS = (
    "毫秒", "分钟", "小时", "字符", "亿元", "万元", "美元", "token", "tokens",
    "GB", "TB", "MB", "KB", "ms", "μs", "us", "ns", "px", "dp",
    "个", "条", "行", "次", "倍", "核", "字", "轮", "层", "度", "秒", "天",
    "周", "月", "年", "万", "亿", "元", "块", "%", "％", "分", "页", "项", "件",
    "人", "台", "份", "位", "G", "M", "K",
)
_UNIT_ALT = "|".join(re.escape(unit) for unit in sorted(_UNITS, key=len, reverse=True))
_NUM_CORE = r"(?:\d{1,3}(?:,\d{3})+|\d{1,12}(?:\.\d{1,6})?)"
_NUM_RE = re.compile(
    r"(?P<label>[\u3400-\u9fffA-Za-z_]{0,12})\s*(?P<num>" + _NUM_CORE + r")\s*(?P<unit>" + _UNIT_ALT + r")"
)

#: 数字前面的“标签”去掉这些前缀词，保留名词短语
_LABEL_STOP_PREFIXES = tuple(
    sorted(
        (
            "我们的", "你们的", "他们的", "这一版", "这一轮", "这个", "那个", "这些", "那些",
            "我们", "你们", "他们", "所以", "因此", "然后", "并且", "但是", "而且", "如果",
            "因为", "确定", "默认", "总共", "大约", "目前", "现在", "这次", "其中",
            "它", "其", "该", "本", "这", "那", "的", "了", "是", "在", "有", "和", "与",
            "及", "或", "把", "被", "将", "并", "而", "且", "但", "就", "都", "也", "还",
            "很", "最", "更", "再", "先", "过", "约", "共", "第", "每", "为", "按", "以",
            "至少", "至多", "最多", "最少", "不超过", "不少于", "大于", "小于",
        ),
        key=len,
        reverse=True,
    )
)


def _clean_label(label: str) -> str:
    """去掉数字前标签的常见虚词前缀，最多 3 轮，保持确定性。"""
    result = normalize_space(label)
    for _ in range(3):
        changed = False
        for prefix in _LABEL_STOP_PREFIXES:
            if result.startswith(prefix):
                result = result[len(prefix):].strip()
                changed = True
                break
        if not changed or not result:
            break
    return result


def _extract_numbers(text: str, path_spans: list[tuple[int, int]]) -> list[_Hit]:
    hits: list[_Hit] = []
    for match in _NUM_RE.finditer(text):
        if _span_overlaps(match.start(), match.end(), path_spans):
            continue  # 路径里的行号/版本号不单独算数字事实
        label = _clean_label(match.group("label"))
        num = match.group("num")
        unit = match.group("unit")
        value = f"{num}{unit}"
        body = f"{label} {value}" if label else value
        hits.append(
            _Hit(match.start(), match.end(), "number", label or f"num:{unit}", value, body)
        )
    return hits


# ---------------------------------------------------------------------------
# 位置匹配：参数 key=value / key: value
# ---------------------------------------------------------------------------
_PARAM_BLACKLIST = frozenset(
    {
        "注意", "提示", "说明", "备注", "例如", "比如", "如下", "因此", "所以",
        "但是", "如果", "因为", "原因", "结果", "结论", "问题", "风险",
        "http", "https", "ftp", "file", "ws", "wss", "mailto",
    }
)
_PARAM_RE = re.compile(
    r"(?<![\w:/.\\-])(?P<key>[\u3400-\u9fffA-Za-z_][\u3400-\u9fffA-Za-z0-9_.\-]{0,39})"
    r"\s*(?P<sep>[=:：])\s*"
    r"(?P<value>[^\s，。；、,;:：!?？\"'()（）\[\]{}]{1,120})"
)

#: 中文 key 里出现这些词说明是“句子”而不是“参数名”，直接拒绝
_PARAM_KEY_REJECT_PARTS = (
    "决定", "确定", "选择", "采用", "改用", "保持", "禁用", "放弃", "必须", "禁止",
    "只能", "不能", "不得", "不要", "标准库", "待定", "待确认", "未决", "注意", "说明",
    "这轮", "本轮", "这个", "那个", "我们", "然后", "但是", "如果", "因为", "所以",
    "硬约束", "软约束", "约束", "规则", "要求", "计划", "目标", "背景", "铺垫", "结论",
    "TODO", "todo", "TBD", "tbd", "FIXME",
)
_PARAM_KEY_REJECT_SUFFIXES = ("为", "是", "用", "的", "了", "在", "有", "把", "将")


def _param_key_rejected(key: str, sep: str) -> bool:
    """判断 key 是否只是句子里被误认成参数名的片段。"""
    if not key:
        return True
    if len(key) == 1 and key.isascii() and key.isalpha() and sep in ":：":
        return True  # Windows 盘符
    if not key.isascii() and len(key) > 16:
        return True  # 过长的中文 key 基本是句子
    for part in _PARAM_KEY_REJECT_PARTS:
        if part in key:
            return True
    for suffix in _PARAM_KEY_REJECT_SUFFIXES:
        if key.endswith(suffix):
            return True
    return False



def _extract_params(text: str) -> list[_Hit]:
    hits: list[_Hit] = []
    for match in _PARAM_RE.finditer(text):
        key = normalize_space(match.group("key"))
        value = normalize_space(match.group("value"))
        sep = match.group("sep")
        if not key or not value:
            continue
        if _param_key_rejected(key, sep):
            continue
        if key in _PARAM_BLACKLIST:
            continue
        if value.startswith("//"):
            continue  # URL 协议头，不是参数
        if len(key) > 40 or len(value) > 120:
            continue
        hits.append(
            _Hit(match.start(), match.end(), "param", key, value, f"{key}={value}")
        )
    return hits


# ---------------------------------------------------------------------------
# 句子级匹配：决策 / 约束 / 未决
# ---------------------------------------------------------------------------
_DECISION_WORDS = tuple(
    sorted(
        (
            "决定", "确定", "选择", "选定", "采用", "选用", "改用", "换成", "弃用",
            "禁用", "废止", "放弃", "保持", "保留", "冻结", "定稿", "统一用", "优先",
            "先做", "不做", "暂不", "不用", "改用",
        ),
        key=len,
        reverse=True,
    )
)

_CONSTRAINT_WORDS = tuple(
    sorted(
        (
            "必须", "禁止", "仅能", "只能", "只能使用", "不超过", "至少", "至多",
            "不能", "不得", "不许", "不要", "无需", "不调用", "不允许", "标准库",
            "纯 stdlib", "零依赖", "强制", "务必", "上限", "下限", "须",
        ),
        key=len,
        reverse=True,
    )
)

_OPEN_WORDS = (
    "待定", "待确认", "待补充", "待办", "未决", "未定", "TODO", "todo", "TBD",
    "FIXME", "需要确认", "以后再", "不确定", "暂缓", "留待", "待评估", "待商定",
)
_QUESTION_WORDS = ("是否", "要不要", "怎么", "如何", "哪个", "什么时候", "为什么", "能不能")
_QUESTION_TAIL = ("？", "?")

#: 决策词前面出现这些词时，说明它是“待定/约束”语境，不再重复抽成决策
_DECISION_NEGATIVE_PREFIXES = ("待", "未", "不", "暂", "另", "既然")
_DECISION_CONSTRAINT_PREFIXES = ("必须", "禁止", "只能", "仅能", "不得", "不要", "一律")


def _find_word(text: str, start: int, end: int, words: tuple[str, ...]) -> tuple[int, str] | None:
    """在 [start, end) 内找最先出现的关键词，返回 (位置, 词)。"""
    best: tuple[int, str] | None = None
    for word in words:
        index = text.find(word, start, end)
        if index < 0:
            continue
        if best is None or index < best[0] or (index == best[0] and len(word) > len(best[1])):
            best = (index, word)
    return best


def _clip_sentence(raw: str) -> str:
    return clip(normalize_space(raw), _CLAUSE_CLIP)


def _extract_sentence_facts(text: str) -> tuple[list[_Hit], list[tuple[int, int]]]:
    """抽取 constraint/decision/open，返回命中与已覆盖的句区间（供 fact 兜底排除）。"""
    hits: list[_Hit] = []
    used_spans: list[tuple[int, int]] = []
    for start, end in _sentences(text):
        raw = text[start:end]
        if not raw.strip():
            continue
        sentence = _clip_sentence(raw)
        decided: set[str] = set()

        # 约束：每句最多一条，key 取最先出现的关键词
        found = _find_word(text, start, end, _CONSTRAINT_WORDS)
        if found is not None:
            position, word = found
            if not (word == "仅" and text[max(0, position - 1):position] == "不"):
                hits.append(_Hit(position, end, "constraint", word, sentence, sentence))
                decided.add("constraint")

        # 决策：避开“待定/必须”语境；同句已抽约束时只在决策词不在约束词后 3 字内才抽
        found = _find_word(text, start, end, _DECISION_WORDS)
        if found is not None:
            position, word = found
            prefix = text[max(0, position - 2):position]
            negative = any(prefix.endswith(item) for item in _DECISION_NEGATIVE_PREFIXES)
            constrained = any(prefix.endswith(item) for item in _DECISION_CONSTRAINT_PREFIXES)
            if not negative and not constrained:
                hits.append(_Hit(position, end, "decision", word, sentence, sentence))
                decided.add("decision")

        # 未决：关键词命中，或“是否/怎么…”疑问句
        open_word = None
        for word in _OPEN_WORDS:
            if word in raw:
                open_word = word
                break
        if open_word is None and raw.rstrip().endswith(_QUESTION_TAIL):
            if any(word in raw for word in _QUESTION_WORDS):
                open_word = "待确认"
        if open_word is not None:
            hits.append(_Hit(start, end, "open", open_word, sentence, sentence))
            decided.add("open")

        if decided & {"constraint", "decision", "open"}:
            used_spans.append((start, end))
    return hits, used_spans


# ---------------------------------------------------------------------------
# 兜底：事实句
# ---------------------------------------------------------------------------
_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def _extract_fallback_facts(
    text: str, used_spans: list[tuple[int, int]]
) -> list[_Hit]:
    hits: list[_Hit] = []
    for start, end in _sentences(text):
        if _span_overlaps(start, end, used_spans):
            continue
        raw = text[start:end].strip()
        if len(raw) < 8:
            continue
        if not _CJK_RE.search(raw):
            continue  # 纯 ASCII 碎片不做兜底事实
        sentence = _clip_sentence(raw)
        hits.append(_Hit(start, end, "fact", "fact", sentence, sentence))
    return hits


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def _dedupe_hits(hits: list[_Hit]) -> list[_Hit]:
    """按 (kind, key, value) 去重，保留最先出现（位置最小）的一条。"""
    seen: set[tuple[str, str, str]] = set()
    unique: list[_Hit] = []
    for hit in hits:
        signature = (hit.kind, hit.key.lower(), hit.value.lower())
        if signature in seen:
            continue
        seen.add(signature)
        unique.append(hit)
    return unique


def extract_facts(text: str, *, turn: int = 0, source: str = "user") -> list[ContextFact]:
    """从一段文本中确定性地抽取关键事实（返回 ContextFact 列表）。"""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not text.strip():
        return []

    path_hits = _extract_paths(text)
    path_spans = [(hit.start, hit.end) for hit in path_hits]

    hits: list[_Hit] = []
    hits.extend(_extract_numbers(text, path_spans))
    params = _extract_params(text)
    hits.extend(params)
    sentence_hits, used_spans = _extract_sentence_facts(text)
    hits.extend(sentence_hits)
    hits.extend(_extract_fallback_facts(text, used_spans))
    hits.extend(path_hits)  # 路径命中在稍后统一排序

    hits.sort(key=lambda hit: (hit.priority, hit.start, hit.kind))
    hits = _dedupe_hits(hits)

    counters: dict[str, int] = {}
    facts: list[ContextFact] = []
    for index, hit in enumerate(hits):
        cap = MAX_PER_KIND.get(hit.kind, 6)
        if counters.get(hit.kind, 0) >= cap:
            continue
        counters[hit.kind] = counters.get(hit.kind, 0) + 1
        facts.append(
            ContextFact(
                # 内容确定性 ID：同一段文本重复抽取得到同样的 id（可幂等去重），
                # 也避开 schemas.short_id 在同一纳秒内可能碰撞的问题。
                fact_id="fact_"
                + stable_hash(turn, source, index, hit.kind, hit.key, hit.value, hit.text, length=10),
                kind=hit.kind,
                key=hit.key,
                value=hit.value,
                text=hit.text,
                turn=int(turn),
                priority=hit.priority,
                source=str(source),
            )
        )
    return facts


def extract_key_facts(text: str) -> list[dict]:
    """轻量版抽取：只返回 dict（{kind,key,value,text,priority}），便于无 schemas 依赖的场景。"""
    return [
        {
            "kind": fact.kind,
            "key": fact.key,
            "value": fact.value,
            "text": fact.text,
            "priority": fact.priority,
        }
        for fact in extract_facts(text)
    ]


__all__ = [
    "FACT_PRIORITIES",
    "MAX_PER_KIND",
    "extract_facts",
    "extract_key_facts",
]
