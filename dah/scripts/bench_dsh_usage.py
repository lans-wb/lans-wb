#!/usr/bin/env python3
"""DSH 对 DAH 工具组的**真实调用率**度量（不依赖模型自述，只读会话日志）。

数据源
------
`$DSH_HOME/sessions/<project>/<session>/session.v4.jsonl.zstd`（DSH 会话事件流，zstd 压缩 JSONL）。
只读，不写回任何会话文件。

为什么需要它
------------
工具组做得好 ≠ DSH 会调用。历史争议点是「DSH 到底有没有在用」，过去只能靠主观印象。
本脚本把这件事变成可复算的数字：**改动前 48 个主会话 / 17,390 次工具调用里，
`mcp__dah__dah` 在工具表出现 0 次，DAH 被调用 4 次（0.02%），且全是 23 工具老模式。**
（2026-11-21 起 DAH 改为 pinned 常驻；改动后的数字用 `--split` 对照。）

指标定义（口径固定，改口径必须改本文件版本号）
----------------------------------------------
- `tool_calls`：`tool/call` 事件总数（所有工具，含 MCP 与插件工具）。
- `dah_calls`：`name` 以 `mcp__dah__` 开头的调用（`dah` 主入口 + `dah_help` 目录）。
- `activation_calls`：`mcp__router__search_and_activate`（懒加载路由器）调用数；
  `activation_mentions_dah`：其中参数里出现 `dah` 的条数 —— 这才是「主动去找 DAH」的动作。
- `dah_visible`：该会话的 `request/header.tools` 里是否出现过 `mcp__dah__dah`。
  **不可见 = 结构上不可调用**（必须先激活），这是调用率的第一道门槛。
- `prompt`：真人输入（`user/message` 且 `source.kind == "user"`），注入块（AGENTS.md、
  MCP 目录、runtime context、skill 目录、team message）全部排除，不污染统计。
- `segment`：一个 prompt + 它之后直到下一个 prompt 的所有工具调用。
- `opportunity`：prompt 文本命中 T1（DAH 独有/明显更省）或 T2（DAH 有等价内建）信号。
  一个 prompt 可命中多个家族；headline 用「至少命中一个 T1」。
- `covered`：该 opportunity 的 segment（或紧邻的下一个 segment）里出现了 `dah` 调用。
- `coverage`：covered / opportunities。分三个口径报告：
  1. `coverage_t1`：全量分母（诚实值）；
  2. `coverage_t1_visible`：只算 `dah_visible` 的会话（「能看见时用不用」）；
  3. `coverage_t1_invisible`：只算不可见会话（结构上就调不到）。

**目标函数（2026-11-21 晚口径修正）**：需要工具的活**优先走 DAH**；它做不了再自己造工具。
- **T1 召回**要高：内建做不到、要多步拼 shell 的活，该交给 DAH —— 低了说明模型想不起它（唯一门禁项）。
- **T2 覆盖**不是负向指标：口径已改为「优先调它」，内建等价的活由 DAH 接手属预期行为。
  `t2_over_use` 只作观察项（看有没有空转/重复调用），**不进任何门禁**。

退出码
------
0 = 度量完成（仅测量，不判好坏；阈值判定用 `--gate`）
1 = `--gate` 给定阈值且实测低于阈值
2 = 找不到会话目录 / 解压依赖缺失（会打印原因与安装命令）

用法
----
    python scripts/bench_dsh_usage.py                  # 人读摘要
    python scripts/bench_dsh_usage.py --json           # 只打印 JSON（仍写 data/bench/dsh_usage.json）
    python scripts/bench_dsh_usage.py --detail         # 附会话明细（最多 20 行）
    python scripts/bench_dsh_usage.py --since 2026-11-21
    python scripts/bench_dsh_usage.py --split 2026-11-22   # 前后对比（before/after）
    python scripts/bench_dsh_usage.py --gate 0.60      # coverage_t1 低于 60% 时退出码 1
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

VERSION = "1.0.0"
REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "data" / "bench"
JSON_PATH = BENCH_DIR / "dsh_usage.json"
STDOUT_PATH = BENCH_DIR / "dsh_usage_stdout.txt"

DAH_TOOL_PREFIX = "mcp__dah__"
#: 分组模式（v0.5+）：只有 2 个工具，schema 1,115 字符 ≈ 394 tokens。本次要教模型用的就是这两个。
DAH_GROUP_TOOLS = frozenset({"mcp__dah__dah", "mcp__dah__dah_help"})
DAH_MAIN = "mcp__dah__dah"
DAH_HELP = "mcp__dah__dah_help"
ROUTER_TOOL = "mcp__router__search_and_activate"
LEGACY_ROUTER_TOOL = "mcp_load_tools"

#: 注入消息的 `source.kind`（**不是**真人输入，必须排除）。
#: 只认 `kind == "user"`，比按前缀黑名单更稳（新增注入不会污染统计）。
INJECTED_KINDS = frozenset(
    {
        "mcp-lazy",
        "agent-instructions",
        "runtime-context",
        "time-context",
        "skill-catalog",
        "user-approval",
        "agent-message",
        "subagent-settled",
        "tool-jobs",
        "compact-checkpoint",
        "repeat-tool-reminder",
        "permission",
        "plugin:dsh-openwolf",
    }
)

# --------------------------------------------------------------------------- #
# 机会信号：T1 = DAH 独有/明显更省（内建工具做不到或要多步 shell）
#           T2 = DAH 有等价内建工具（read/write/pwsh 也能做，只是更啰嗦）
# 每个家族一个正则；命中即记一次 opportunity（按家族去重计数）。
# --------------------------------------------------------------------------- #
SIGNALS: tuple[tuple[str, str, str], ...] = (
    # --- T1 ---
    ("decode", "T1", r"乱码|解码|编解码|base64|十六进制|hex[\s_-]?dump|\bxor\b|异或|加壳|脱壳|解包|解压|压缩包|\.rar|\.7z|文件头|魔数|未知格式|\.pyc|莫斯|摩斯|凯撒|rot13|url[\s_]?encode|gbk|utf-?16|ansi|编码转换"),
    ("data", "T1", r"\bjson\b|\bcsv\b|\byaml\b|\btoml\b|\bsqlite\b|jsonpath|表格数据|列名|列宽|聚合|透视|字段名"),
    ("office", "T1", r"\bpdf\b|\bdocx?\b|\bxlsx?\b|\bpptx?\b|\bword\b|\bexcel\b|\bppt\b|电子表格|幻灯片"),
    ("time", "T1", r"时区|\bcron\b|工作日|相差.{0,4}天|时间戳|北京时间|\butc\b|日期格式化|第几周|加.{0,3}(天|小时|分钟)后"),
    ("media", "T1", r"\bexif\b|图片.{0,6}(尺寸|信息|主色|格式)|主色|缩略|转码|\bsvg\b|\bbmp\b|\bgif\b|\bjpeg\b|像素"),
    ("net", "T1", r"发.{0,3}(个|一个).{0,3}请求|\bhttp\b|接口.{0,4}(测试|调试|冒烟|文档|联调)|下载|网页正文|抓.{0,3}网页|状态码|\bapi\b"),
    ("calc", "T1", r"精确|加总|合计|预算|占比|增速|汇率|核对.{0,4}数字|算一下|计算.{0,6}(总和|平均|比例)|求和"),
    ("error", "T1", r"报错|traceback|stack[\s_-]?trace|堆栈|异常|崩溃|不工作|跑不起来|为什么.{0,6}(失败|报错|不对)|闪退"),
    ("report", "T1", r"生成.{0,6}报告|周报|日报|readme|变更日志|changelog|测试报告"),
    ("text", "T1", r"正则|\bdiff\b|去重|替换.{0,4}(全部|所有|批量)|抽.{0,6}(url|链接|邮箱|ip)|字数|排版"),
    # --- T2 ---
    ("file", "T2", r"读取?.{0,4}文件|写入?.{0,4}文件|新建文件|列出.{0,4}(目录|文件)|目录树|\bglob\b|搜索.{0,4}文件|重命名|复制.{0,4}文件|删除.{0,4}文件|\bmd5\b|\bsha256\b|哈希"),
    ("sys", "T2", r"内存|磁盘|端口|进程|环境变量|剪贴板|\bcpu\b|系统信息|显卡"),
    ("flow", "T2", r"批量.{0,6}(处理|转换|改名)|流水线|一次跑完|多步|批量重命名"),
)

_COMPILED: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (fam, tier, re.compile(pat, re.IGNORECASE)) for fam, tier, pat in SIGNALS
)


#: 严格口径只算「内建工具做不到、DAH 是唯一/最省路径」的家族。
#: error/calc/net 在闲聊里会误命中（例：「CPU 占比」「系统不崩溃」「它调用工具不好」），
#: 所以只进宽口径；严格口径才是「不用 DAH 就是亏」的样本。
STRICT_FAMILIES = frozenset({"decode", "data", "office", "time", "media", "report", "text"})


def est_tokens(text: str) -> int:
    """与 `dah.toolgroup.est_tokens` 同口径：CJK 1 token/字，其余 3.6 字符/token。"""
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff")
    return int(round(cjk + (len(text) - cjk) / 3.6))


def _dah_schema_size() -> tuple[int, int] | None:
    """实算 DAH 两个工具的 schema 字符/token（不硬编码，改了描述自动跟着变）。"""
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from dah import toolgroup as tg  # noqa: PLC0415

        text = json.dumps(tg.build_server().tool_specs(), ensure_ascii=False)
        return len(text), tg.est_tokens(text)
    except Exception:
        return None


def classify_signals(text: str) -> list[tuple[str, str]]:
    """返回命中的 (family, tier) 列表（保序去重）。"""
    if not text:
        return []
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for family, tier, pat in _COMPILED:
        if family in seen:
            continue
        if pat.search(text):
            hits.append((family, tier))
            seen.add(family)
    return hits


# --------------------------------------------------------------------------- #
# 会话读取
# --------------------------------------------------------------------------- #
def _decompress(path: Path) -> bytes:
    try:
        import zstandard as zstd  # type: ignore[import-not-found]
    except ImportError:
        try:
            from compression import zstd as czstd  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - 环境缺依赖
            raise RuntimeError(
                "需要 zstandard（推荐）或 Python ≥3.14 的 stdlib compression.zstd；"
                "安装：<slm2-root>\\.venv\\Scripts\\python.exe -m pip install zstandard"
            ) from exc
        with path.open("rb") as fh:
            return czstd.ZstdFile(fh, "rb").read()  # type: ignore[no-any-return]
    with path.open("rb") as fh, zstd.ZstdDecompressor().stream_reader(fh) as reader:
        return reader.read()


@dataclass
class Segment:
    """一个真人 prompt + 它触发的工具调用。"""

    index: int
    text: str
    calls: list[str] = field(default_factory=list)

    @property
    def signals(self) -> list[tuple[str, str]]:
        return classify_signals(self.text)

    @property
    def tier1(self) -> list[str]:
        return [fam for fam, tier in self.signals if tier == "T1"]


@dataclass
class SessionStat:
    session_id: str
    project: str
    cwd: str = ""
    depth: int = 0
    models: set[str] = field(default_factory=set)
    createdAt: int = 0
    tool_calls: int = 0
    dah_calls: int = 0
    dah_group_calls: int = 0
    dah_help_calls: int = 0
    activation_calls: int = 0
    activation_mentions_dah: int = 0
    dah_visible: bool = False
    dah_group_visible: bool = False
    tool_count: int = 0
    tooltable_chars: int = 0
    segments: list[Segment] = field(default_factory=list)

    @property
    def dah_mode(self) -> str:
        """会话里 DAH 以什么形态存在：group=2 工具常驻模式；legacy=23 工具老模式；hidden=不在工具表。"""
        if self.dah_group_visible:
            return "group"
        if self.dah_visible:
            return "legacy"
        return "hidden"

    @property
    def started(self) -> datetime:
        return datetime.fromtimestamp(self.createdAt / 1000, tz=timezone.utc).astimezone()

    @property
    def all_signals(self) -> list[list[tuple[str, str]]]:
        return [s.signals for s in self.segments]


def _tool_names_from_header(payload: dict[str, Any]) -> tuple[list[str], int]:
    """返回 (工具名列表, 工具表 JSON 字符数)。字符数用于 token 账（整份 schema，不是只有名字）。"""
    tools = payload.get("header", {}).get("tools") or []
    names: list[str] = []
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            names.append(tool["name"])
    return names, len(json.dumps(tools, ensure_ascii=False)) if tools else 0


def _text_of(message: dict[str, Any]) -> str:
    parts = []
    for item in message.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(parts)


def scan_session(path: Path) -> SessionStat | None:
    """解析一个会话文件；坏文件返回 None（不让单点失败打断全局统计）。"""
    try:
        raw = _decompress(path)
    except Exception:
        return None
    stat = SessionStat(session_id=path.parent.name, project=path.parent.parent.name)
    current: Segment | None = None
    max_tool_chars = 0
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line or line[0] != "{":
            continue
        # 先做子串粗筛，避免逐行 json 解析 32k+ 无关事件
        if (
            '"tool/call"' not in line
            and '"request/header"' not in line
            and '"user/message"' not in line
            and '"type":"session"' not in line.replace(" ", "")
        ):
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        etype = event.get("type")
        data = event.get("data") or {}
        if etype == "session":
            stat.cwd = str(event.get("cwd") or "")
            stat.depth = int(event.get("delegationDepth") or 0)
            stat.createdAt = int(event.get("createdAt") or 0)
        elif etype == "tool/call":
            name = str(data.get("name") or "")
            stat.tool_calls += 1
            if current is not None:
                current.calls.append(name)
            if name.startswith(DAH_TOOL_PREFIX):
                stat.dah_calls += 1
                if name in DAH_GROUP_TOOLS:
                    stat.dah_group_calls += 1
                if name == DAH_HELP:
                    stat.dah_help_calls += 1
            elif name in (ROUTER_TOOL, LEGACY_ROUTER_TOOL):
                stat.activation_calls += 1
                args = str(data.get("arguments") or "")
                if "dah" in args.lower():
                    stat.activation_mentions_dah += 1
        elif etype == "request/header":
            names, chars = _tool_names_from_header(data)
            if names:
                if not stat.tool_count:
                    stat.tool_count = len(names)
                max_tool_chars = max(max_tool_chars, chars)
                if any(n.startswith(DAH_TOOL_PREFIX) for n in names):
                    stat.dah_visible = True
                if DAH_MAIN in names:
                    stat.dah_group_visible = True
            config = data.get("header", {}).get("config") or {}
            if config.get("provider") or config.get("model"):
                stat.models.add(f"{config.get('provider')}/{config.get('model')}")
        elif etype == "user/message":
            source = data.get("source") or {}
            kind = str(source.get("kind") or "")
            if kind != "user":
                continue  # 注入块 / 团队消息 / 审批通知，统统不算真人输入
            text = _text_of(data).strip()
            if not text:
                continue
            current = Segment(index=len(stat.segments), text=text)
            stat.segments.append(current)
    stat.tooltable_chars = max_tool_chars
    return stat


def _session_files(dsh_home: Path) -> list[Path]:
    return sorted(dsh_home.glob("sessions/*/*/session.v4.jsonl.zstd"), key=lambda p: p.stat().st_mtime)


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
@dataclass
class Metrics:
    sessions: int = 0
    subagent_sessions: int = 0
    tool_calls: int = 0
    dah_calls: int = 0
    dah_group_calls: int = 0
    dah_help_calls: int = 0
    sessions_with_dah: int = 0
    sessions_dah_visible: int = 0
    sessions_group_visible: int = 0
    mode_counts: Counter = field(default_factory=Counter)
    activation_calls: int = 0
    activation_mentions_dah: int = 0
    prompts: int = 0
    opportunities_t1: int = 0
    covered_t1: int = 0
    opportunities_t2: int = 0
    covered_t2: int = 0
    #: T2（内建等价）也被 DAH 接手的次数 —— v1.1 起**不再是负向指标**：
    #: 口径是「需要工具优先调 DAH」，T2 覆盖属预期行为，这里只观察是否空转/重复。
    t2_over_use: int = 0
    opp_t1_invisible: int = 0
    covered_t1_invisible: int = 0
    opp_t1_visible: int = 0
    covered_t1_visible: int = 0
    opp_strict: int = 0
    covered_strict: int = 0
    opp_strict_visible: int = 0
    covered_strict_visible: int = 0
    family_opp: Counter = field(default_factory=Counter)
    family_covered: Counter = field(default_factory=Counter)
    substitutes: Counter = field(default_factory=Counter)
    tooltable_tokens: int = 0
    tooltable_samples: int = 0
    uncovered_examples: list[dict[str, Any]] = field(default_factory=list)

    def _pct(self, num: int, den: int) -> float | None:
        return None if den == 0 else round(100.0 * num / den, 2)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions,
            "subagent_sessions": self.subagent_sessions,
            "tool_calls": self.tool_calls,
            "dah_calls": self.dah_calls,
            "dah_group_calls": self.dah_group_calls,
            "dah_help_calls": self.dah_help_calls,
            "dah_share_pct_of_tool_calls": self._pct(self.dah_calls, self.tool_calls),
            "sessions_with_dah": self.sessions_with_dah,
            "sessions_with_dah_pct": self._pct(self.sessions_with_dah, self.sessions),
            "sessions_dah_visible": self.sessions_dah_visible,
            "sessions_dah_visible_pct": self._pct(self.sessions_dah_visible, self.sessions),
            "sessions_group_visible": self.sessions_group_visible,
            "sessions_group_visible_pct": self._pct(self.sessions_group_visible, self.sessions),
            "mode_counts": dict(self.mode_counts),
            "activation_calls": self.activation_calls,
            "activation_mentions_dah": self.activation_mentions_dah,
            "prompts": self.prompts,
            "opportunities_t1": self.opportunities_t1,
            "covered_t1": self.covered_t1,
            "coverage_t1_pct": self._pct(self.covered_t1, self.opportunities_t1),
            "opportunities_strict": self.opp_strict,
            "covered_strict": self.covered_strict,
            "coverage_strict_pct": self._pct(self.covered_strict, self.opp_strict),
            "strict_visible_opportunities": self.opp_strict_visible,
            "strict_visible_covered": self.covered_strict_visible,
            "coverage_strict_visible_pct": self._pct(self.covered_strict_visible, self.opp_strict_visible),
            "opportunities_t2": self.opportunities_t2,
            "covered_t2": self.covered_t2,
            "coverage_t2_pct": self._pct(self.covered_t2, self.opportunities_t2),
            "t2_over_use": self.t2_over_use,
            "t1_invisible_opportunities": self.opp_t1_invisible,
            "t1_invisible_covered": self.covered_t1_invisible,
            "coverage_t1_invisible_pct": self._pct(self.covered_t1_invisible, self.opp_t1_invisible),
            "t1_visible_opportunities": self.opp_t1_visible,
            "t1_visible_covered": self.covered_t1_visible,
            "coverage_t1_visible_pct": self._pct(self.covered_t1_visible, self.opp_t1_visible),
            "by_family": {
                fam: {
                    "opportunities": self.family_opp.get(fam, 0),
                    "covered": self.family_covered.get(fam, 0),
                    "coverage_pct": self._pct(self.family_covered.get(fam, 0), self.family_opp.get(fam, 0)),
                }
                for fam in sorted(self.family_opp)
            },
            "substituted_tools_when_uncovered": dict(self.substitutes.most_common(12)),
            "tooltable_tokens_avg": (
                round(self.tooltable_tokens / self.tooltable_samples, 1) if self.tooltable_samples else 0
            ),
            "uncovered_examples": self.uncovered_examples[:12],
        }


def aggregate(stats: Iterable[SessionStat], *, include_subagents: bool) -> Metrics:
    metrics = Metrics()
    for stat in stats:
        if stat.depth > 0:
            metrics.subagent_sessions += 1
            if not include_subagents:
                continue
        metrics.sessions += 1
        metrics.prompts += len(stat.segments)
        metrics.tool_calls += stat.tool_calls
        metrics.dah_calls += stat.dah_calls
        metrics.dah_group_calls += stat.dah_group_calls
        metrics.dah_help_calls += stat.dah_help_calls
        metrics.activation_calls += stat.activation_calls
        metrics.activation_mentions_dah += stat.activation_mentions_dah
        metrics.sessions_with_dah += 1 if stat.dah_calls else 0
        metrics.sessions_dah_visible += 1 if stat.dah_visible else 0
        metrics.sessions_group_visible += 1 if stat.dah_group_visible else 0
        metrics.mode_counts[stat.dah_mode] += 1
        if stat.tooltable_chars:
            # 工具表是英文为主的 JSON，按 2.6 字符/token 估（保守，与 DSH 实测口径接近）
            metrics.tooltable_tokens += int(stat.tooltable_chars / 2.6)
            metrics.tooltable_samples += 1
        for idx, seg in enumerate(stat.segments):
            signals = seg.signals
            if not signals:
                continue
            next_calls = stat.segments[idx + 1].calls if idx + 1 < len(stat.segments) else []
            used_dah = any(c.startswith(DAH_TOOL_PREFIX) for c in seg.calls) or any(
                c.startswith(DAH_TOOL_PREFIX) for c in next_calls
            )
            t1_families = [fam for fam, tier in signals if tier == "T1"]
            t2_families = [fam for fam, tier in signals if tier == "T2"]
            strict_families = [fam for fam in t1_families if fam in STRICT_FAMILIES]
            if strict_families:
                metrics.opp_strict += 1
                metrics.covered_strict += 1 if used_dah else 0
                if stat.dah_visible:
                    metrics.opp_strict_visible += 1
                    metrics.covered_strict_visible += 1 if used_dah else 0
            if t1_families:
                metrics.opportunities_t1 += 1
                metrics.covered_t1 += 1 if used_dah else 0
                if stat.dah_visible:
                    metrics.opp_t1_visible += 1
                    metrics.covered_t1_visible += 1 if used_dah else 0
                else:
                    metrics.opp_t1_invisible += 1
                    metrics.covered_t1_invisible += 1 if used_dah else 0
                for fam in t1_families:
                    metrics.family_opp[fam] += 1
                    if used_dah:
                        metrics.family_covered[fam] += 1
                if not used_dah:
                    if len(metrics.uncovered_examples) < 12:
                        metrics.uncovered_examples.append(
                            {
                                "session": stat.session_id,
                                "families": t1_families,
                                "text": seg.text[:160].replace("\n", " "),
                                "tools_used": [c for c in seg.calls if not c.startswith(DAH_TOOL_PREFIX)][:6],
                            }
                        )
                    for name in seg.calls:
                        if not name.startswith(DAH_TOOL_PREFIX):
                            metrics.substitutes[name] += 1
            if t2_families:
                metrics.opportunities_t2 += 1
                metrics.covered_t2 += 1 if used_dah else 0
                if used_dah:
                    metrics.t2_over_use += 1
                for fam in t2_families:
                    metrics.family_opp[fam] += 1
                    if used_dah:
                        metrics.family_covered[fam] += 1
    return metrics


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def _bar(pct: float | None, width: int = 16) -> str:
    if pct is None:
        return "n/a"
    filled = int(round(pct / 100 * width))
    return "█" * filled + "·" * (width - filled)


def render(metrics: Metrics, *, label: str, detail: list[SessionStat] | None, gate: float | None) -> str:
    d = metrics.as_dict()
    lines: list[str] = []
    add = lines.append
    add(f"=== DAH 调用率实测 [{label}]  v{VERSION} ===")
    add(
        f"会话 {d['sessions']}（子代理 {d['subagent_sessions']} 已{'计入' if d['subagent_sessions'] and metrics.sessions > d['subagent_sessions'] else '排除'}）"
        f" · 真人提问 {d['prompts']} · 工具调用 {d['tool_calls']:,}"
    )
    add("")
    add("【1. 可见性】不可见 = 结构上就调不到")
    modes = d.get("mode_counts") or {}
    add(
        f"  会话形态：group（2 工具常驻）{modes.get('group', 0)} 个"
        f" · legacy（23 工具）{modes.get('legacy', 0)} 个"
        f" · hidden（不在工具表，需先激活）{modes.get('hidden', 0)} 个"
    )
    add(
        f"  分组模式工具在工具表里的会话：{d['sessions_group_visible']}/{d['sessions']}"
        f" ({d['sessions_group_visible_pct']}%)"
    )
    add(
        f"  通过路由器激活（含提到 dah）：{d['activation_calls']} 次调用"
        f"，其中参数含 dah 的 {d['activation_mentions_dah']} 次"
    )
    add("")
    add("【2. 实际调用】")
    add(
        f"  dah 调用 {d['dah_calls']} 次 / 工具调用 {d['tool_calls']:,}"
        f" = {d['dah_share_pct_of_tool_calls']}%"
        f"（其中分组模式 {d['dah_group_calls']} 次，dah_help {d['dah_help_calls']} 次）"
    )
    add(f"  用过 DAH 的会话：{d['sessions_with_dah']}/{d['sessions']} ({d['sessions_with_dah_pct']}%)")
    add("")
    add("【3. 机会窗口（双向：T1 该用到、T2 别抢）】")
    add(
        f"  T1 召回 · 严格（内建做不到的活，越高越好）：{d['opportunities_strict']} 个机会，覆盖 {d['covered_strict']}"
        f" → {d['coverage_strict_pct']}%  {_bar(d['coverage_strict_pct'])}"
    )
    add(
        f"    只看可见会话：{d['strict_visible_covered']}/{d['strict_visible_opportunities']}"
        f" = {d['coverage_strict_visible_pct']}%"
    )
    add(
        f"  T1 召回 · 宽口径（含 error/calc/net 等易误命中家族）：{d['opportunities_t1']} 个机会，覆盖 {d['covered_t1']}"
        f" → {d['coverage_t1_pct']}%  {_bar(d['coverage_t1_pct'])}"
    )
    add(
        f"    只看可见会话：{d['t1_visible_covered']}/{d['t1_visible_opportunities']}"
        f" = {d['coverage_t1_visible_pct']}%"
        f" · 不可见会话：{d['t1_invisible_covered']}/{d['t1_invisible_opportunities']}"
        f" = {d['coverage_t1_invisible_pct']}%"
    )
    add(
        f"  T2 覆盖（内建等价，优先口径下属预期）：{d['opportunities_t2']} 个机会里 DAH 接了 {d['t2_over_use']} 次"
        f"（{d['coverage_t2_pct']}%）——观察项，不进任何门禁"
    )
    if d["by_family"]:
        add("  按家族：")
        for fam, row in sorted(d["by_family"].items(), key=lambda kv: -kv[1]["opportunities"]):
            add(
                f"    {fam:7s} {row['covered']:4d}/{row['opportunities']:<4d}"
                f" {str(row['coverage_pct']) + '%':>7s}  {_bar(row['coverage_pct'])}"
            )
    if d["substituted_tools_when_uncovered"]:
        add("  未覆盖时模型改用了：" + "，".join(f"{k}×{v}" for k, v in d["substituted_tools_when_uncovered"].items()))
    add("")
    add("【4. Token 账】")
    schema = _dah_schema_size()
    schema_txt = f"{schema[0]:,} 字符 ≈ {schema[1]} tokens" if schema else "（未能导入 dah.toolgroup，跳过）"
    share = ""
    if schema and d["tooltable_tokens_avg"]:
        share = f" → 占工具表 {schema[1] / d['tooltable_tokens_avg'] * 100:.1f}%"
    add(f"  工具表均值 ≈ {d['tooltable_tokens_avg']:,} tokens/请求；DAH 两个工具 schema = {schema_txt}{share}")
    if d["uncovered_examples"]:
        add("")
        add("【5. 未覆盖样本（机会出现了但没用 DAH）】")
        for ex in d["uncovered_examples"][:6]:
            add(f"  · [{'/'.join(ex['families'])}] {ex['text'][:90]}")
            add(f"      → 改用了 {ex['tools_used']}")
    if detail:
        add("")
        add("【6. 会话明细（只列有提问的会话；dah>0 或 visible=True 的排前）】")
        rows = [s for s in detail if s.segments]
        rows.sort(key=lambda s: (-s.dah_calls, -int(s.dah_visible), -s.tool_calls))
        for stat in rows[:20]:
            add(
                f"  {stat.session_id[:20]} depth={stat.depth} tools={stat.tool_calls} "
                f"dah={stat.dah_calls} visible={stat.dah_visible} prompts={len(stat.segments)} "
                f"table_tokens≈{int(stat.tooltable_chars / 2.6):,} "
                f"models={'/'.join(sorted(stat.models))[:40]}"
            )
    add("")
    if gate is not None:
        cov = d["coverage_t1_pct"] or 0.0
        verdict = "PASS" if cov >= gate * 100 else "FAIL"
        add(f"门禁：coverage_t1 {cov}% {'≥' if verdict == 'PASS' else '<'} 阈值 {gate * 100:.0f}% → {verdict}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DSH 对 DAH 的调用率度量（只读会话日志）")
    parser.add_argument("--dsh-home", default=os.environ.get("DSH_HOME") or str(Path.home() / ".dsh"))
    parser.add_argument("--json", action="store_true", help="只打印 JSON")
    parser.add_argument("--detail", action="store_true", help="附会话明细")
    parser.add_argument("--include-subagents", action="store_true", help="把子代理会话计入（默认排除）")
    parser.add_argument("--since", default="", help="只统计该日期（YYYY-MM-DD）之后开始的会话")
    parser.add_argument("--split", default="", help="按该日期把结果拆成 before/after 两段")
    parser.add_argument("--gate", type=float, default=None, help="coverage_t1 阈值（0~1），低于则退出码 1")
    parser.add_argument("--limit", type=int, default=0, help="只扫最近 N 个会话（调试用）")
    parser.add_argument("--out", default=str(JSON_PATH), help="结果 JSON 写到哪里（默认 data/bench/dsh_usage.json）")
    args = parser.parse_args(argv)

    dsh_home = Path(args.dsh_home).expanduser()
    if not dsh_home.exists():
        print(f"[fail] 找不到 DSH_HOME：{dsh_home}", file=sys.stderr)
        return 2
    files = _session_files(dsh_home)
    if not files:
        print(f"[fail] {dsh_home} 下没有 sessions/*/*/session.v4.jsonl.zstd", file=sys.stderr)
        return 2
    if args.limit:
        files = files[-args.limit :]

    since: datetime | None = None
    if args.since:
        since = datetime.strptime(args.since, "%Y-%m-%d").astimezone()
    split: datetime | None = None
    if args.split:
        split = datetime.strptime(args.split, "%Y-%m-%d").astimezone()

    stats: list[SessionStat] = []
    failed = 0
    for path in files:
        stat = scan_session(path)
        if stat is None:
            failed += 1
            continue
        if since and stat.started < since:
            continue
        stats.append(stat)

    if not stats:
        print("[fail] 没有可统计的会话（检查 --since）", file=sys.stderr)
        return 2

    def _run(subset: list[SessionStat], label: str) -> Metrics:
        m = aggregate(subset, include_subagents=args.include_subagents)
        text = render(m, label=label, detail=stats if args.detail else None, gate=args.gate)
        if not args.json:
            print(text)
            print()
        return m

    payload: dict[str, Any] = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": VERSION,
        "dsh_home": str(dsh_home),
        "sessions_scanned": len(files),
        "sessions_failed": failed,
        "window": {"since": args.since or None, "include_subagents": args.include_subagents},
    }
    blocks: list[tuple[str, Metrics]] = []
    if split:
        before = [s for s in stats if s.started < split]
        after = [s for s in stats if s.started >= split]
        blocks.append((f"before {args.split}", _run(before, f"before {args.split}") if before else Metrics()))
        blocks.append((f"after {args.split}", _run(after, f"after {args.split}") if after else Metrics()))
        payload["split"] = {"date": args.split}
        payload["blocks"] = {label: m.as_dict() for label, m in blocks}
        headline = blocks[-1][1]
    else:
        headline = _run(stats, "全部")
        payload["metrics"] = headline.as_dict()

    payload["headline_coverage_t1_pct"] = headline.as_dict()["coverage_t1_pct"]

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=1))

    if args.gate is not None:
        cov = payload["headline_coverage_t1_pct"]
        if cov is None or cov < args.gate * 100:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
