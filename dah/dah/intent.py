"""① 意图门控与模糊检测（OWNED BY teammate: front-half）。

目标：输入一段用户请求，判断“是否足够明确”，并给出缺失的澄清维度。
全部用确定性规则：关键词/句式/结构信号 + 权重打分，不调模型，目标 P95 < 5ms。

接口契约（不得改签名）：
    detect(text: str, *, context: str = "") -> IntentResult
    explain(result: IntentResult) -> str

实现要点：
- 规则表 `_RULES`：每条 = (意图类型, 权重, 正则, 证据标签)，命中即累加权重并记录 signals；
- 结构信号单独加权：文件清单 / CLI 语法 / 错误堆栈 / 测试提及；
- 取最高分意图；接近/同分时按固定优先级裁决
  （debug > build_project > modify_code > analyze > plan > explain > qa）；
- 六个维度（purpose/constraints/success/scope/io/environment）逐项用正则判定“是否已提供”；
- clear 按意图类型差异化判定：构建类必须有成功标准；调试类必须有报错/现象证据；
- 占位符（随便/待定/TODO）或明确矛盾（既要标准库又要第三方）→ clear=False；
- normalized_goal 去掉客套话后压缩到 500 字符内；language 用字符分布判定；
- 任意输入（None/非字符串/超长文本）都返回结构化结果，不抛未捕获异常；
- 同一输入两次调用，除 elapsed_ms 外结果完全一致（纯函数）。
"""

from __future__ import annotations

import re
import time
import unicodedata
from typing import Pattern

from .schemas import DIMENSIONS, IntentResult

#: 同分裁决优先级（数字越小越优先）
_INTENT_PRIORITY: dict[str, int] = {
    "debug": 0,
    "build_project": 1,
    "modify_code": 2,
    "analyze": 3,
    "plan": 4,
    "explain": 5,
    "qa": 6,
    "unknown": 9,
}

#: 意图中文名（explain/问题生成复用）
INTENT_LABELS: dict[str, str] = {
    "build_project": "从需求交付可运行项目",
    "modify_code": "修改/扩展已有代码",
    "debug": "定位并修复失败",
    "explain": "解释代码/方案",
    "qa": "问答",
    "plan": "只要计划/设计",
    "analyze": "数据分析/统计",
    "unknown": "无法判定",
}

#: 维度中文名
DIMENSION_LABELS: dict[str, str] = {
    "purpose": "目的",
    "constraints": "硬约束",
    "success": "成功标准",
    "scope": "范围",
    "io": "输入输出",
    "environment": "环境/依赖",
}

#: 各意图“应有维度”：缺失超过容错个数 → clear=False
_REQUIRED_DIMS: dict[str, tuple[str, ...]] = {
    "build_project": ("purpose", "scope", "success", "io", "environment"),
    "modify_code": ("purpose", "scope", "io", "success"),
    "debug": ("purpose", "io"),
    "plan": ("purpose", "scope", "success"),
    "analyze": ("purpose", "io", "success", "scope"),
    "explain": ("purpose",),
    "qa": ("purpose",),
}

#: 容许缺失的维度个数（0 = 全部必需）
_ALLOWED_MISSING: dict[str, int] = {
    "build_project": 1,
    "modify_code": 1,
    "debug": 0,
    "plan": 1,
    "analyze": 1,
    "explain": 0,
    "qa": 0,
}

#: 意图最低分门槛（低于此分归为 unknown）
_UNKNOWN_THRESHOLD = 1.0

_MAX_GOAL_CHARS = 500
_MAX_SIGNALS = 24

# ---------------------------------------------------------------------------
# 意图规则表：(意图类型, 权重, 正则, 证据标签)
# ---------------------------------------------------------------------------
_RULES: tuple[tuple[str, float, Pattern[str], str], ...] = (
    # ---- debug：报错/失败/修复 ----
    (
        "debug",
        3.2,
        re.compile(
            r"(?:报错|错误信息|异常|崩溃|闪退|失败|不工作|不能工作|无法运行|无法启动"
            r"|跑不起来|运行不了|不能用|不好用|不起作用|没生效|没反应|不行了|不对劲|不符合预期"
            r"|没写(?:进|入)|没(?:有)?保存|有(?:个)?(?:问题|毛病)|出(?:了)?(?:问题|错)|卡住|超时|挂了)"
        ),
        "kw:故障现象",
    ),
    (
        "debug",
        3.0,
        re.compile(r"(?:修复|排查|调试|定位)\s*(?:一下|下)?\s*(?:这个|该|它|这些|报错|问题|bug|缺陷|失败|原因)?"),
        "kw:修复排查",
    ),
    (
        "debug",
        2.8,
        re.compile(r"(?:为什么|怎么|如何|怎样).{0,10}(?:报错|出错|失败|崩溃|不对|挂了|没生效|不行)"),
        "kw:故障原因",
    ),
    (
        "debug",
        2.5,
        re.compile(r"(?:怎么|如何|怎样)\s*(?:修|改|解决|处理)(?:一下|下)?(?:这|该)?(?:个)?(?:问题|bug|报错|错误)?"),
        "kw:怎么修",
    ),
    (
        "debug",
        2.0,
        re.compile(
            r"(?:traceback|exception|error:|stack trace|segfault|crash"
            r"|not working|does(?:n'?t| not) work|fix (?:the |this )?(?:bug|issue|error))",
            re.I,
        ),
        "kw:error-en",
    ),
    # ---- build_project：从零交付可运行产物 ----
    (
        "build_project",
        4.0,
        re.compile(r"(?:做|写|开发|实现|搭建|构建|创建|生成|交付|完成)\s*(?:一|壹)?(?:个|套|款|份|项)"),
        "kw:构建量词",
    ),
    (
        "build_project",
        3.0,
        re.compile(r"(?:从零|从无到有|从头)(?:开始)?(?:实现|搭建|开发|构建|写)"),
        "kw:从零构建",
    ),
    (
        "build_project",
        2.5,
        re.compile(r"(?:完整|可运行|可用|能跑|能用)的?(?:项目|程序|系统|工具|应用|网站|小游戏|脚本|CLI|服务)"),
        "kw:可交付物",
    ),
    (
        "build_project",
        2.0,
        re.compile(r"(?:项目|系统|工具|应用|网站)的?(?:需求|目标|要求)\s*(?:是|为|[:：])"),
        "kw:需求目标",
    ),
    (
        "build_project",
        2.0,
        re.compile(r"\b(?:build|create|develop|implement|write)\s+(?:a|an|the)\b", re.I),
        "kw:build-en",
    ),
    (
        "build_project",
        1.6,
        re.compile(r"(?:交付|产出|输出)\s*(?:一|壹)?(?:个|套|款|份)?"),
        "kw:交付",
    ),
    (
        "build_project",
        1.4,
        re.compile(r"(?:需求|要求)\s*[:：]"),
        "kw:需求段落",
    ),
    # ---- modify_code：改已有代码 ----
    (
        "modify_code",
        3.2,
        re.compile(
            r"(?:在|给|为|对)\s*(?:现有|已有|原来|当前|这个|这段|上面的)\s*"
            r"(?:项目|代码|文件|模块|函数|类|实现|逻辑|配置)"
        ),
        "kw:在现有代码上",
    ),
    (
        "modify_code",
        3.0,
        re.compile(r"(?:重构|改造|迁移|升级|扩展|接入|替换|拆分|抽成|抽取|兼容旧)"),
        "kw:重构改造",
    ),
    (
        "modify_code",
        2.8,
        re.compile(r"(?:新增|添加|加上|补充|删除|去掉|移除|改成|改为|增加)\s*(?:一?个|一?条|该|这个|其)?"),
        "kw:增删改",
    ),
    (
        "modify_code",
        2.4,
        re.compile(
            r"(?:修改|改动|调整|改改|改)\s*(?:一下|下)?\s*"
            r"(?:现有|已有|原来|这个|该|它|代码|文件|函数|模块|逻辑|实现|配置|接口|脚本"
            r"|run\.bat|main\.py|[\w/.-]+\.(?:py|bat|md|json))"
        ),
        "kw:修改代码对象",
    ),
    (
        "modify_code",
        2.0,
        re.compile(
            r"\b(?:modify|refactor|patch|add (?:a )?(?:feature|command|option)|update the code)\b",
            re.I,
        ),
        "kw:modify-en",
    ),
    # ---- analyze：数据分析/统计 ----
    (
        "analyze",
        2.6,
        re.compile(
            r"(?:分析|统计|汇总|聚合|计算|算出|算一下|求和|求平均|占比|趋势|报表|图表"
            r"|可视化|排名|分布|平均值|标准差|同比|环比|对比)"
        ),
        "kw:分析统计",
    ),
    (
        "analyze",
        1.4,
        re.compile(
            r"\b(?:analy[sz]e|aggregate|statistics|summary|report|chart|dashboard)\b", re.I
        ),
        "kw:analyze-en",
    ),
    # ---- plan：只要计划/设计 ----
    (
        "plan",
        2.8,
        re.compile(r"(?:开发|实施|执行|测试|迁移|项目|交付|研发)?计划"),
        "kw:计划",
    ),
    (
        "plan",
        2.8,
        re.compile(r"(?:方案|规划|排期|路线图|里程碑|技术选型|架构设计|实施方案|步骤清单|任务拆分)"),
        "kw:计划方案",
    ),
    (
        "plan",
        2.2,
        re.compile(r"(?:实施方案|技术方案|设计方案|迁移方案|落地方案|总体方案)"),
        "kw:实施方案",
    ),
    (
        "plan",
        1.6,
        re.compile(r"(?:步骤|清单)"),
        "kw:步骤清单",
    ),
    (
        "plan",
        4.0,
        re.compile(r"(?:做|出|给|写|制定|列|来)\s*(?:一?个|份)?\s*(?:计划|方案|规划|排期)"),
        "kw:要计划",
    ),
    (
        "plan",
        2.0,
        re.compile(r"(?:设计|规划|制定|拆分|编排|排期)\s*(?:一下|下|一?个)?"),
        "kw:规划设计",
    ),
    (
        "plan",
        1.5,
        re.compile(r"(?:先|只)(?:要|给|出|需)?\s*(?:一?个)?\s*(?:计划|方案|设计|思路|步骤)"),
        "kw:只要计划",
    ),
    (
        "plan",
        1.8,
        re.compile(r"\b(?:plan|roadmap|design doc|architecture|milestones?)\b", re.I),
        "kw:plan-en",
    ),
    # ---- explain：解释原理/代码 ----
    (
        "explain",
        3.0,
        re.compile(
            r"(?:解释|讲解|讲讲|说明白|说明一下|什么意思|含义|原理|机制|为什么|怎么实现"
            r"|如何实现|怎么工作|工作原理|执行过程|帮我理解|理解一下|看不懂|科普|作用是)"
        ),
        "kw:解释原理",
    ),
    (
        "explain",
        1.5,
        re.compile(r"\b(?:explain|walk me through|how does .{0,20}work|what does .{0,20} do|why does)\b", re.I),
        "kw:explain-en",
    ),
    # ---- qa：一般问答 ----
    (
        "qa",
        3.0,
        re.compile(r"(?:^|[，,。；;：:\s])(?:什么是|啥是|何为)"),
        "kw:什么是",
    ),
    (
        "qa",
        2.5,
        re.compile(r"是什么(?!意思)"),
        "kw:是什么",
    ),
    (
        "qa",
        2.5,
        re.compile(r"(?:区别|差异|不同|哪个好|哪个更|优缺点|对比|利弊)"),
        "kw:区别对比",
    ),
    (
        "qa",
        2.0,
        re.compile(r"(?:如何|怎么|怎样)\s*(?:选择|选型|取舍|判断)"),
        "kw:如何选择",
    ),
    (
        "qa",
        2.2,
        re.compile(r"\b(?:what is|what are|which (?:is|one)|difference between|compare)\b", re.I),
        "kw:qa-en",
    ),
    (
        "qa",
        0.4,
        re.compile(r"(?:吗|呢)"),
        "kw:疑问助词",
    ),
    (
        "qa",
        0.4,
        re.compile(r"[？?]"),
        "kw:问号",
    ),
)

#: 结构信号（按证据加权）
_FILE_LIST_RE = re.compile(r"\b[\w./\\-]+\.(?:py|md|txt|json|toml|csv|bat|sh|yaml|yml)\b")
_CLI_RE = re.compile(r"(?:CLI|命令行|子命令|argparse|--help|python\s+\S+\.py)", re.I)
_ERROR_TRACE_RE = re.compile(r"(?:Traceback|File \".*\", line \d+|Exception|Error:)", re.I)
_TEST_RE = re.compile(r"(?:pytest|单元测试|测试用例|测试通过|用例覆盖|unittest)", re.I)

#: 六维证据正则
_PURPOSE_RE = re.compile(
    r"(?:做|写|开发|实现|搭建|构建|创建|生成|交付|完成|修改|改动|改改|改|重构|优化|调整|修复|修"
    r"|排查|定位|解释|说明|分析|统计|计算|算|计划|规划|设计|查|找|告诉|介绍|比较|对比|理解|讲解|看"
    r"|增加|新增|添加|删除|去掉|替换|接入|迁移|升级|扩展)"
)
_CONSTRAINT_RE = re.compile(
    r"(?:必须|不能|禁止|不得|不要|不需要|仅|只能|只用|只使用|只依赖|限制|不超过|至少|最多"
    r"|上限|下限|以内|兼容|保持不变|向后兼容|不变|标准库|离线|无第三方|不引入|版本|python\s*3"
    r"|py3|字数|预算|时限|截止|范围内|无需|不得使用|只能使用)"
)
_SUCCESS_RE = re.compile(
    r"(?:成功|验收|通过|测试|可运行|能运行|能跑|能用|能启动|启动|正确|准确|一致|输出格式|退出码"
    r"|断言|覆盖|支持|打印|返回|生成|完成|满足|达到|≥|>=|至少|能看到|结果|全绿|平均|标准差"
    r"|总和|合计|总计|占比|排名|前\s*\d+|下降|上升|最多|最少|最高|最低|找出|筛选)"
)
_SCOPE_RE = re.compile(
    r"(?:功能|模块|页面|接口|命令|子命令|文件|目录|范围|包括|包含|支持|实现"
    r"|项目|任务|工具|系统|CLI|命令行|报表|脚本|方法|字段|流程|函数|类|步骤|清单|配置"
    r"|[\w/.-]+\.(?:py|bat|md|json|csv))"
)
_IO_RE = re.compile(
    r"(?:输入|输出|读取|写入|存储|保存|加载|导入|导出|数据|CSV|JSON|SQLite|sqlite"
    r"|参数|返回|打印|字段|接口|API|画面|窗口|界面|显示|键盘|鼠标|日志|路径|文件)"
)
_DEBUG_IO_RE = re.compile(
    r"(?:报错|错误信息|异常|日志|traceback|复现|现象|用例|启动|运行|命令|输入|输出|版本|环境)"
)
_ENV_RE = re.compile(
    r"(?:python\s*\d|python3|py3|版本|虚拟环境|venv|windows|linux|macos|mac"
    r"|操作系统|运行环境|依赖|第三方|标准库|离线|无网络|安装|pip|requirements|docker"
    r"|树莓派|android|ios|flask|fastapi|django|pygame|numpy|pandas|pytest|argparse"
    r"|click|requests|httpx|tkinter|pyqt|sqlite)",
    re.I,
)

#: 占位符 / 矛盾 / 客套话
_PLACEHOLDER_RE = re.compile(
    r"(随便|看着办|你看着办|都行|都可以|无所谓|不知道|待定|TODO|TBD|todo|再说|暂定|还没想好|不确定)"
)
#: 不可验证的质量诉求（“好一点/优化一下”没有验收口径 → 必须澄清成功标准）
_VAGUE_QUALITY_RE = re.compile(
    r"(?:好一点|好一些|更好|好看点|差不多|凑合|感觉|体验好|优化一下|优化下|完善一下|改得更好)"
)
_CONFLICT_RES = (
    re.compile(r"(?:不要|不能|禁止).{0,8}(?:但|却|同时).{0,8}(?:要|需要|必须)"),
    re.compile(
        r"(?:仅使用|只用|只依赖)\s*(?:python\s*)?标准库|无第三方|禁止第三方|不引入第三方",
        re.I,
    ),
)
_THIRD_PARTY_RE = re.compile(
    r"\b(?:pygame|flask|fastapi|django|numpy|pandas|requests|httpx|click|typer|rich"
    r"|pillow|matplotlib|scipy|sqlalchemy)\b",
    re.I,
)

_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:你好|您好|嗨|hi|hello|hey|请问|请|麻烦|帮我|帮忙|替我|给我|我想|我想要"
    r"|我需要|我要|能不能|可以|能否|劳驾|谢谢|辛苦|那个)[，,。.!！、:：\s]*)+",
    re.I,
)
_POLITE_SUFFIX_RE = re.compile(
    r"(?:[，,。.!！?\s]*(?:谢谢|感谢|拜托|辛苦了|好吗|行吗|可以吗|好不好|吧|哈|哦|呀))+\s*$"
)
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

#: 维度提问顺序（按影响面从大到小；不同意图可微调）
_DIM_ASK_ORDER: dict[str, tuple[str, ...]] = {
    "build_project": ("success", "scope", "io", "environment", "constraints", "purpose"),
    "modify_code": ("scope", "success", "io", "constraints", "purpose", "environment"),
    "debug": ("io", "purpose", "success", "scope", "constraints", "environment"),
    "plan": ("scope", "success", "purpose", "io", "environment", "constraints"),
    "analyze": ("success", "scope", "io", "purpose", "constraints", "environment"),
    "explain": ("purpose", "scope", "success", "constraints", "io", "environment"),
    "qa": ("purpose", "scope", "success", "constraints", "io", "environment"),
    "unknown": ("purpose", "scope", "success", "io", "constraints", "environment"),
}

_DEFAULT_ASK_ORDER: tuple[str, ...] = (
    "purpose",
    "scope",
    "success",
    "constraints",
    "io",
    "environment",
)

#: 六维通用问题库（clarify 模板库更细；此处只给门控用的简短具体问题）
_DIM_QUESTIONS: dict[str, str] = {
    "purpose": "你希望我最终交付什么？（可运行项目 / 代码修改 / 故障定位 / 解释 / 计划 / 数据分析）",
    "constraints": "有哪些硬约束必须遵守？（依赖限制、Python 版本、不能使用的库、时间/预算上限）",
    "success": "怎样算完成？请给出可验证的成功标准（例如：pytest 全绿、命令退出码 0、输出指定格式）。",
    "scope": "范围包括哪些功能/文件？哪些明确不做？",
    "io": "输入输出是什么形式？（输入来源、数据格式、输出文件/命令/界面）",
    "environment": "运行环境是什么？（操作系统、Python 版本、可用依赖、是否离线）",
}

_TYPE_DIM_QUESTIONS: dict[tuple[str, str], str] = {
    ("debug", "io"): "请贴出完整报错信息与复现步骤（执行的命令 + 输出 + 相关代码位置）。",
    ("analyze", "io"): "数据来源与格式是什么？（文件路径、字段、需要统计的指标）",
    ("analyze", "success"): "统计结果要什么形式？（终端输出 / CSV / Markdown 报表，具体指标）",
    ("plan", "scope"): "计划针对哪个范围？（项目/模块/时间区间/交付阶段）",
    ("modify_code", "scope"): "要改哪些文件/函数？改完后哪些行为必须保持不变？",
}


# ---------------------------------------------------------------------------
# 公共辅助函数
# ---------------------------------------------------------------------------
def normalize_goal(text: object) -> str:
    """去掉客套话、压缩空白并截断到 500 字符内（纯函数）。"""
    raw = _prepare(text)
    goal = " ".join(raw.split())
    previous = None
    while goal and goal != previous:
        previous = goal
        goal = _POLITE_PREFIX_RE.sub("", goal, count=1).strip()
        goal = _POLITE_SUFFIX_RE.sub("", goal, count=1).strip()
    return goal[:_MAX_GOAL_CHARS]


def detect(text: str, *, context: str = "") -> IntentResult:
    """确定性意图门控：分类 + 六维缺失检测 + 澄清问题（不抛异常）。"""
    started = time.perf_counter()
    raw = _prepare(text)
    ctx = _prepare(context)
    classification_text = raw if raw.strip() else ctx

    goal = normalize_goal(raw if raw.strip() else ctx)
    inferred = goal if goal else " ".join(classification_text.split())[:_MAX_GOAL_CHARS]

    signals: list[str] = []
    scores, rule_signals = _score_intents(classification_text)
    signals.extend(rule_signals)

    placeholder = _match_first(_PLACEHOLDER_RE, raw) or _match_first(_PLACEHOLDER_RE, ctx)
    if placeholder:
        signals.append(f"placeholder:{placeholder}")
    conflict = _detect_conflict(raw + "\n" + ctx)
    if conflict:
        signals.append(f"conflict:{conflict}")

    intent_type, confidence = _pick_intent(scores)
    if not classification_text.strip():
        intent_type, confidence = "unknown", 0.1
        signals.append("empty:input")

    # 不可验证的质量诉求只对“要动手做”的意图算阻塞（问答里的“哪个更好”是问题本身，不算模糊）
    actionable = intent_type in ("build_project", "modify_code", "debug", "plan", "analyze")
    vague = _match_first(_VAGUE_QUALITY_RE, raw) if actionable else ""
    if vague:
        signals.append(f"vague:{vague}")

    dimension_flags = _detect_dimensions(raw + "\n" + ctx, intent_type)
    missing = [dim for dim in DIMENSIONS if not dimension_flags.get(dim, False)]

    clear = _is_clear(intent_type, dimension_flags, inferred, placeholder, conflict, vague)
    questions = _build_questions(
        intent_type,
        missing,
        placeholder,
        conflict,
        missed_success=(
            (intent_type == "build_project" and not dimension_flags.get("success", False))
            or (bool(vague) and not dimension_flags.get("success", False))
        ),
        vague=vague,
    )

    language = "zh" if _CJK_RE.search(raw) or not _LATIN_RE.search(raw) else "en"
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    return IntentResult(
        clear=clear,
        intent_type=intent_type,
        confidence=confidence,
        signals=_dedupe(signals)[:_MAX_SIGNALS],
        missing=missing,
        questions=questions,
        normalized_goal=inferred,
        language=language,
        elapsed_ms=elapsed_ms,
    )


def explain(result: IntentResult) -> str:
    """把门控结果渲染成可读的中文诊断串（确定性、无异常）。"""
    data = _coerce_result(result)
    label = INTENT_LABELS.get(data.intent_type, data.intent_type)
    lines = [f"意图：{label}（{data.intent_type}，置信度 {data.confidence:.2f}）"]
    lines.append(f"是否明确：{'是' if data.clear else '否'}")
    if data.normalized_goal:
        lines.append(f"目标句：{data.normalized_goal}")
    if data.signals:
        lines.append("证据：" + "、".join(data.signals))
    if data.missing:
        labels = [DIMENSION_LABELS.get(dim, dim) for dim in data.missing]
        lines.append("缺失维度：" + "、".join(labels))
    if data.questions:
        lines.append("建议问题：")
        for index, question in enumerate(data.questions, start=1):
            lines.append(f"  {index}. {question}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 内部实现
# ---------------------------------------------------------------------------
_LATIN_RE = re.compile(r"[A-Za-z]")


def _prepare(value: object) -> str:
    """统一文本输入：None/非字符串安全转换 + Unicode 规范化。"""
    if isinstance(value, str):
        raw = value
    elif value is None:
        raw = ""
    else:
        raw = str(value)
    normalized = unicodedata.normalize("NFKC", raw)
    return normalized.replace("\r\n", "\n").replace("\r", "\n").strip()


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _match_first(pattern: Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(0) if match else ""


def _score_intents(text: str) -> tuple[dict[str, float], list[str]]:
    """规则加权打分（确定性），返回 (各意图得分, 证据标签)。"""
    scores: dict[str, float] = {}
    signals: list[str] = []
    lowered = text
    for intent_type, weight, pattern, label in _RULES:
        if pattern.search(lowered):
            scores[intent_type] = scores.get(intent_type, 0.0) + weight
            signals.append(label)
    # 结构信号：只加在证据明确的位置，避免噪声
    if _FILE_LIST_RE.search(text):
        scores["build_project"] = scores.get("build_project", 0.0) + 0.4
        scores["modify_code"] = scores.get("modify_code", 0.0) + 0.3
        signals.append("struct:file-list")
    if _CLI_RE.search(text):
        scores["build_project"] = scores.get("build_project", 0.0) + 0.8
        signals.append("struct:cli-syntax")
    if _ERROR_TRACE_RE.search(text):
        scores["debug"] = scores.get("debug", 0.0) + 1.5
        signals.append("struct:error-trace")
    if _TEST_RE.search(text):
        scores["build_project"] = scores.get("build_project", 0.0) + 0.4
        signals.append("struct:test-mention")
    return scores, signals


def _pick_intent(scores: dict[str, float]) -> tuple[str, float]:
    """取最高分意图；低于门槛归 unknown；置信度按分差平滑计算。"""
    if not scores:
        return "unknown", 0.1
    best = max(
        scores,
        key=lambda name: (scores[name], -_INTENT_PRIORITY.get(name, 9)),
    )
    best_score = scores[best]
    if best_score < _UNKNOWN_THRESHOLD:
        return "unknown", 0.15
    second = max((value for name, value in scores.items() if name != best), default=0.0)
    confidence = min(
        0.98,
        0.45
        + 0.09 * min(best_score, 5.0)
        + 0.03 * min(max(0.0, best_score - second), 3.0),
    )
    return best, round(max(0.35, confidence), 2)


def _detect_dimensions(text: str, intent_type: str) -> dict[str, bool]:
    """六维证据检测（纯正则，确定性）。"""
    dimension_flags = {
        "constraints": bool(_CONSTRAINT_RE.search(text)),
        "success": bool(_SUCCESS_RE.search(text)),
        "scope": bool(_SCOPE_RE.search(text)),
        "environment": bool(_ENV_RE.search(text)),
    }
    io_pattern: Pattern[str] = _DEBUG_IO_RE if intent_type == "debug" else _IO_RE
    has_io = bool(io_pattern.search(text)) or bool(_IO_RE.search(text))
    dimension_flags["io"] = has_io

    if intent_type in ("qa", "explain", "plan"):
        # 问答/解释/计划类请求本身就是目的陈述，只需要内容非空
        has_purpose = bool(normalize_goal(text))
    else:
        has_purpose = bool(_PURPOSE_RE.search(text)) and len(normalize_goal(text)) >= 4
    dimension_flags["purpose"] = has_purpose
    return dimension_flags


def _is_clear(
    intent_type: str,
    dimension_flags: dict[str, bool],
    goal: str,
    placeholder: str,
    conflict: str,
    vague: str = "",
) -> bool:
    """按意图类型判定请求是否足够明确到可以执行。"""
    if intent_type not in _REQUIRED_DIMS:
        return False
    if placeholder or conflict:
        return False
    if len(goal) < 2:
        return False
    # “好一点/优化一下”这类不可验证的质量诉求必须给出成功标准
    if vague and not dimension_flags.get("success", False):
        return False
    required = _REQUIRED_DIMS[intent_type]
    missing_required = [dim for dim in required if not dimension_flags.get(dim, False)]
    if len(missing_required) > _ALLOWED_MISSING.get(intent_type, 0):
        return False
    # 构建类必须给出成功标准（否则做完也没有验收口径）
    if intent_type == "build_project" and not dimension_flags.get("success", False):
        return False
    if intent_type in ("qa", "explain") and len(goal) < 4:
        return False
    return True


def _build_questions(
    intent_type: str,
    missing: list[str],
    placeholder: str,
    conflict: str,
    *,
    missed_success: bool = False,
    vague: str = "",
) -> list[str]:
    """生成 1~3 条具体问题（明确时返回空列表）。"""
    questions: list[str] = []
    if intent_type == "unknown":
        questions.append(
            "你希望我做什么类型的工作？（构建可运行项目 / 修改现有代码 / 排查故障 / 解释说明 / 问答 / 只出计划 / 数据分析）"
        )
    if placeholder:
        questions.append("请把“随便/待定”的部分替换成具体要求：目标、范围与成功标准各是什么？")
    if conflict:
        questions.append("检测到互相矛盾的约束（标准库 vs 第三方依赖 / 不要但又要），请确认以哪一条为准？")
    if vague:
        questions.append("请给出可验证的成功标准：改完后用什么命令/指标判定“好一点”？")

    order = _DIM_ASK_ORDER.get(intent_type, _DEFAULT_ASK_ORDER)
    for dim in order:
        if len(questions) >= 3:
            break
        if dim not in missing:
            continue
        question = _TYPE_DIM_QUESTIONS.get((intent_type, dim)) or _DIM_QUESTIONS.get(dim, "")
        if question:
            questions.append(question)

    if not questions and missed_success:
        questions.append(_DIM_QUESTIONS["success"])
    if not questions and intent_type != "unknown":
        return []
    return _dedupe(questions)[:3]


def _detect_conflict(text: str) -> str:
    """检测明确的约束矛盾（标准库 vs 第三方 / 不要但又要）。"""
    if _CONFLICT_RES[0].search(text):
        return "既要限制又要违反限制"
    if _CONFLICT_RES[1].search(text) and _THIRD_PARTY_RE.search(text):
        return "标准库/无第三方 与 第三方依赖并存"
    return ""


def _coerce_result(value: object) -> IntentResult:
    """把 dict/None 等任意输入收敛为 IntentResult（explain 用）。"""
    if isinstance(value, IntentResult):
        return value
    if isinstance(value, dict):
        try:
            return IntentResult.from_dict(value)
        except (TypeError, ValueError):
            return IntentResult()
    return IntentResult()
