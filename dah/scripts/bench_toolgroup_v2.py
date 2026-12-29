#!/usr/bin/env python3
"""DAH 工具组 **v1.0.0（31 action / 11 家族）** token 审计与行为基准。

为什么单独一个脚本
------------------
v0.5 的 `scripts/token_audit.py` / `scripts/bench_toolgroup.py` 绑定的是 16 action 口径，
v0.6 新增了 `code` / `calc` / `learn` 三个 action、`context` 新增 build/resume/boost、
并且新增了「路由歧义/失败时自动用经验+账本补上下文」。本脚本按 **31 action（20 老 + 11 kit 家族）** 重新度量，
不改 `dah/toolgroup.py`，只复用 `scripts/token_audit.py` 里的度量原语（同一套口径）。

产物（两个 JSON，raw 数字可直接复算）
------------------------------------
- `data/bench/token_audit_v2.json`：schema 成本（group/full × 默认/紧凑两种序列化）、
  31 个 action 的单次输出 token 分布、11 个可映射 action 的 full 双块对照、1/10/50 次投影。
- `data/bench/toolgroup_v2.json`：20 个 action 的行为结果（ok/degraded/单块/预算合规）、
  路由 top1 命中率（≥21 条中文任务）、两次运行的确定性、延迟 p50/p95、新 action 单项耗时。

隔离（**硬约束**）
------------------
导入 dah 之前就把环境变量设好，避免碰到真实经验库 `data/experag.db`（里面有 323 条真实经验）：
- `DAH_DATA_DIR=data/bench/v2_data`（experag.db / toolgroup_logs / 各类账本都落这里）
- `DAH_AUTOCAPTURE=0`（禁止 deliver/verify 成功后自动往真实经验库沉淀）

无 sidecar 时
-------------
`research` / `vision` / `computer` 走本地 sidecar；本脚本默认用 monkeypatch 让 sidecar 不可用，
如实记录 `ok=false` 并标 `degraded=true`，**绝不伪造成功**。需要真实对比时加 `--real-sidecars`。

口径
----
- `schema_chars = len(json.dumps(tool_specs(), ensure_ascii=False))`（默认分隔符）与
  `separators=(",", ":")`（紧凑，即线上 wire 形态）两种都测。
- `est_tokens(text) = cjk*1 + 非cjk/3.6`，优先复用 `dah.toolgroup.est_tokens`（与实现同源）。
- 单次调用输出成本 = 所有 `content` 文本块字符数之和（full 两块 / group 单块）。

用法
----
    python scripts/bench_toolgroup_v2.py                # 打印摘要 + v0.5→v1.0 对比表
    python scripts/bench_toolgroup_v2.py --json          # 同时落盘两个 JSON
    python scripts/bench_toolgroup_v2.py --real-sidecars # 用本机真实 sidecar（慢、依赖环境）
    python scripts/bench_toolgroup_v2.py --runs 2        # 确定性对比轮数（默认 2）

退出码：0=全部断言通过且两轮一致；1=有失败项或不确定。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _path in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import token_audit as ta  # noqa: E402 - 复用同口径度量原语（模块顶层无副作用）

BENCH_DIR = REPO_ROOT / "data" / "bench"
V2_DATA_DIR = BENCH_DIR / "v2_data"
AUDIT_JSON = BENCH_DIR / "token_audit_v2.json"
BENCH_JSON = BENCH_DIR / "toolgroup_v2.json"

DEFAULT_BUDGET = 600
MIN_BUDGET = 120
MAX_BUDGET = 4000
DEFAULT_RUNS = 2
MICRO_REPEATS = 5

#: 正文级确定性比对时排除的 action：输出依赖**进程内状态或运行时刻/机器状态**，不是随机性：
#: - `research`：失败后会进入 90s 冷却，同一进程内重复调用文案从
#:   `不可用（RuntimeError: ...）` 变成 `本地 RAG 冷却中（90s 后重试）`（实测）。
#: - `time`（v1.0.0 家族）：`time.now` 结论里就是当前时刻，两轮之间必然差几秒（实测 mismatch）。
#: - `sys`（v1.0.0 家族）：内存/CPU 占用与进程列表随机器状态变化。
#: 契约只要求 action/ok 一致，故这里只把正文比对降级为"排除后仍成立"。
TEXT_STATEFUL_ACTIONS = frozenset({"research", "time", "sys"})

#: v0.5.0 基线（来自 task-21 的 `data/bench/token_audit.json` + `toolgroup.json`，
#: 被测源码快照 sha256[:16]=9013db25152abb78 / 64,164B）。仅用于对比表，不参与本次测量。
V05_BASELINE = {
    "version": "0.5.0",
    "snapshot_sha": "9013db25152abb78",
    "group_schema_chars": 1045,
    "group_schema_tokens": 399,
    "group_actions": 16,
    "group_call_median_tokens": 136,
    "group_call_max_tokens": 268,
    "group_latency_p50_ms": 2.8,
    "schema_saved_tokens": 4111,
    "schema_saved_pct": 91.2,
    "ok_rate": 100.0,
    "bench_tasks": 33,
}

_LATENCY_RE = re.compile(r"^(DAH\[[a-zA-Z_]+\] (?:ok|fail) )[0-9.]+s", re.MULTILINE)
_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "app.py", line 7, in <module>\n'
    "    main()\n"
    "KeyError: 'user_id'"
)


# ---------------------------------------------------------------------------
# 隔离 + fixture
# ---------------------------------------------------------------------------
def setup_isolation() -> dict[str, Any]:
    """在导入 dah 之前设好隔离环境变量（硬约束：不许碰真实 data/experag.db）。

    同时**重置**隔离目录里的经验库/账本/日志，保证同一命令重跑得到相同数字（可复算）。
    真实库 `data/experag.db` 只做存在性检查，永远不删除、不写入。
    """
    V2_DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["DAH_DATA_DIR"] = str(V2_DATA_DIR)
    os.environ["DAH_AUTOCAPTURE"] = "0"
    os.environ.pop("DAH_PYTHON", None)  # 避免 code(sub=test/run) 误用其它解释器

    real_db = (REPO_ROOT / "data" / "experag.db").resolve()
    reset_files: list[str] = []
    for name in ("experag.db", "context.db", "experience.db", "lessons.db"):
        target = (V2_DATA_DIR / name).resolve()
        # 双保险：只允许删隔离目录下的文件，且绝不能是被测真实库
        if target == real_db or V2_DATA_DIR.resolve() not in target.parents:
            continue
        if target.is_file():
            target.unlink()
            reset_files.append(str(target))
    logs_dir = V2_DATA_DIR / "toolgroup_logs"
    if logs_dir.is_dir():
        for item in logs_dir.glob("*.json*"):
            try:
                item.unlink()
            except OSError:
                pass
        reset_files.append(f"{logs_dir}/*（已清空）")

    return {
        "data_dir": str(V2_DATA_DIR),
        "autocapture": os.environ.get("DAH_AUTOCAPTURE"),
        "real_experag_db": str(real_db),
        "real_experag_db_exists": real_db.is_file(),
        "reset": reset_files,
    }


def real_experag_digest() -> dict[str, Any]:
    """记录真实经验库的指纹，用于事后证明本次测量没有改动它。"""
    path = REPO_ROOT / "data" / "experag.db"
    if not path.is_file():
        return {"exists": False}
    stat = path.stat()
    return {
        "exists": True,
        "size": stat.st_size,
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stat.st_mtime)),
        "sha256_16": hashlib.sha256(path.read_bytes()).hexdigest()[:16],
    }


def make_fixture(root: Path) -> dict[str, Path]:
    """确定性 fixture：一个带 .dah 状态的项目 + 几个可被 code action 读的源码文件。"""
    project = root / "proj"
    dah_dir = project / ".dah"
    dah_dir.mkdir(parents=True, exist_ok=True)
    (dah_dir / "status.json").write_text(
        json.dumps({"phase": "impl", "milestones": [{"seq": 1, "status": "passed"}]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (dah_dir / "state.json").write_text(
        json.dumps({"phase": "impl", "status": "running", "next_action": "跑 milestone 2 门禁"},
                   ensure_ascii=False, indent=2), encoding="utf-8")

    code_root = root / "codefix"
    (code_root / "src").mkdir(parents=True, exist_ok=True)
    (code_root / "src" / "app.py").write_text(
        '"""示例模块（bench fixture）。"""\n'
        "\n"
        "import json\n"
        "\n"
        "DEFAULT_LIMIT = 10\n"
        "\n"
        "\n"
        "def load(path):\n"
        '    """读取 JSON 文件。"""\n'
        '    with open(path, "r", encoding="utf-8") as handle:\n'
        "        return json.load(handle)\n"
        "\n"
        "\n"
        "def summarize(rows, limit=DEFAULT_LIMIT):\n"
        '    """统计前 limit 行的字段数。"""\n'
        "    total = 0\n"
        "    for row in rows[:limit]:\n"
        "        total += len(row)\n"
        "    return total\n",
        encoding="utf-8")
    (code_root / "main.py").write_text(
        '"""入口。"""\n'
        "\n"
        "from src.app import load, summarize\n"
        "\n"
        "\n"
        "def main():\n"
        '    rows = load("data.json")\n'
        "    print(summarize(rows))\n"
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    main()\n",
        encoding="utf-8")
    # v1.0.0 新增家族用的图片夹具（手搓 2x2 RGB PNG，纯 stdlib）
    import binascii as _binascii  # noqa: PLC0415 - 仅此处需要
    import struct as _struct  # noqa: PLC0415

    def _png_chunk(tag: bytes, payload: bytes) -> bytes:
        return (_struct.pack(">I", len(payload)) + tag + payload
                + _struct.pack(">I", _binascii.crc32(tag + payload) & 0xFFFFFFFF))

    _raw = b"\x00" + bytes([255, 0, 0, 0, 255, 0]) + b"\x00" + bytes([0, 0, 255, 255, 255, 0])
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", _struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
           + _png_chunk(b"IDAT", __import__("zlib").compress(_raw))
           + _png_chunk(b"IEND", b""))
    sample_png = root / "sample.png"
    sample_png.write_bytes(png)

    return {"project": project, "code_root": code_root, "png": sample_png}


# ---------------------------------------------------------------------------
# 31 个 action 的安全调用
# ---------------------------------------------------------------------------
def build_action_calls(fixture: dict[str, Path]) -> list[dict[str, Any]]:
    """31 个 canonical action 各自一次安全调用（20 老 + 11 kit 家族；不联网、不伪造）。"""
    ws = str(fixture["project"])
    code_root = str(fixture["code_root"])
    return [
        {"id": "help", "action": "help", "args": {"action": "help", "params": {"query": "交付"}},
         "expect_ok": True, "degraded": False, "note": "action 目录（等价 dah_help）"},
        {"id": "deliver", "action": "deliver", "args": {"action": "deliver"},
         "expect_ok": False, "degraded": False,
         "note": "缺 task → 按契约回 ok=false+最小示例（不触发真实构建）"},
        {"id": "verify", "action": "verify",
         "args": {"action": "verify", "params": {"workspace": ws}},
         "expect_ok": True, "degraded": False, "note": "workspace 有 .dah/status.json+state.json"},
        {"id": "diagnose", "action": "diagnose",
         "args": {"action": "diagnose", "task": _TRACEBACK},
         "expect_ok": True, "degraded": False, "note": "失败归因（确定性规则引擎）"},
        {"id": "reason", "action": "reason",
         "args": {"action": "reason", "task": "选存储方案",
                  "params": {"mode": "decision", "options": ["sqlite", "json"],
                             "criteria": ["简单", "性能"]}},
         "expect_ok": True, "degraded": False, "note": "多准则决策"},
        {"id": "think", "action": "think",
         "args": {"action": "think", "task": "要不要把存储从 JSON 换成 sqlite"},
         "expect_ok": True, "degraded": False, "note": "大声思考"},
        {"id": "research", "action": "research",
         "args": {"action": "research", "task": "Python 的 GIL 是什么"},
         "expect_ok": False, "degraded": True,
         "note": "依赖 slm/RAG sidecar：无 sidecar → 如实 ok=false"
                 "（最终快照 8aa136a4 已修复；早期快照 42ba3fb5 曾返回 ok=true）"},
        {"id": "spec", "action": "spec",
         "args": {"action": "spec", "task": "做一个命令行待办工具，JSON 存储",
                  "params": {"sub": "intent"}},
         "expect_ok": True, "degraded": False, "note": "spec sub=intent"},
        {"id": "design", "action": "design",
         "args": {"action": "design", "task": "深色数据看板 SaaS"},
         "expect_ok": True, "degraded": False, "note": "本地离线设计库"},
        {"id": "vision", "action": "vision",
         "args": {"action": "vision", "params": {"sub": "status"}},
         "expect_ok": False, "degraded": True, "note": "依赖 pc sidecar+VLM：无 sidecar → 如实 ok=false"},
        {"id": "computer", "action": "computer",
         "args": {"action": "computer", "params": {"action": "screen_info"}},
         "expect_ok": False, "degraded": True, "note": "依赖 pc sidecar：无 sidecar → 如实 ok=false"},
        {"id": "recall", "action": "recall",
         "args": {"action": "recall", "params": {"sub": "lesson"}},
         "expect_ok": True, "degraded": False, "note": "教训列表（隔离库为空 → 0 条）"},
        {"id": "context", "action": "context",
         "args": {"action": "context", "params": {"sub": "stats", "workspace": ws}},
         "expect_ok": True, "degraded": False, "note": "上下文账本统计"},
        {"id": "bigproject", "action": "bigproject",
         "args": {"action": "bigproject", "params": {"sub": "scale", "modules": 3}},
         "expect_ok": True, "degraded": False, "note": "规模评估 modules=3"},
        {"id": "code", "action": "code",
         "args": {"action": "code", "params": {"sub": "map", "workspace": code_root}},
         "expect_ok": True, "degraded": False, "note": "v0.6 新增：代码地图"},
        {"id": "calc", "action": "calc",
         "args": {"action": "calc", "params": {"expr": "12% * 300 + 0.1"}},
         "expect_ok": True, "degraded": False, "note": "v0.6 新增：Decimal 精确计算"},
        {"id": "decode", "action": "decode",
         "args": {"action": "decode", "params": {"sub": "auto", "text": "SGVsbG8sIERBSCE="}},
         "expect_ok": True, "degraded": False,
         "note": "v0.7 新增：base64 自动解码（纯本地，无 sidecar）"},
        {"id": "learn", "action": "learn",
         "args": {"action": "learn", "params": {"sub": "search", "query": "导入报错"}},
         "expect_ok": True, "degraded": False, "note": "v0.6 新增：经验检索（隔离库为空）"},
        {"id": "capability", "action": "capability", "args": {"action": "capability"},
         "expect_ok": True, "degraded": False, "note": "能力边界目录"},
        {"id": "bridge", "action": "bridge", "args": {"action": "bridge"},
         "expect_ok": True, "degraded": False,
         "note": "sidecar 可用性查询本身成功即 ok=true（不是依赖 sidecar 的能力）"},
        # ---- v1.0.0 新增 11 个家族（kit）：各一次安全调用 -------------------
        {"id": "file", "action": "file",
         "args": {"action": "file", "params": {
             "sub": "read", "path": str(REPO_ROOT / "README.md"), "lines": 5}},
         "expect_ok": True, "degraded": False,
         "note": "v1.0.0 家族：读文件（read 允许读仓库内文件）"},
        {"id": "text", "action": "text",
         "args": {"action": "text", "params": {
             "sub": "stats", "text": "alpha beta gamma\n第二行中文\n"}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：文本统计（纯内存）"},
        {"id": "data", "action": "data",
         "args": {"action": "data", "params": {
             "sub": "json", "text": '{"kit":"bench","n":3}'}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：JSON 解析（纯内存）"},
        {"id": "net", "action": "net",
         "args": {"action": "net", "params": {
             "sub": "get", "url": "http://127.0.0.1:9/", "timeout": 2}},
         "expect_ok": False, "degraded": True,
         "note": "v1.0.0 家族：本 bench 不联网，用回环关闭端口验证诚实失败（不是缺陷）"},
        {"id": "sys", "action": "sys",
         "args": {"action": "sys", "params": {"sub": "info"}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：系统信息（纯本地）"},
        {"id": "time", "action": "time",
         "args": {"action": "time", "params": {"sub": "now", "zone": "UTC"}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：当前时间（固定时区）"},
        {"id": "media", "action": "media",
         "args": {"action": "media", "params": {"sub": "info",
                                                 "path": str(fixture["png"])}},
         "expect_ok": True, "degraded": False,
         "note": "v1.0.0 家族：图片信息（手搓 2x2 PNG，纯 stdlib 解析）"},
        {"id": "doc", "action": "doc",
         "args": {"action": "doc", "params": {"sub": "md2html", "text": "# Title\n\n- a\n- b\n"}},
         "expect_ok": True, "degraded": False,
         "note": "v1.0.0 家族：Markdown 转 HTML（不依赖外部工具）"},
        {"id": "store", "action": "store",
         "args": {"action": "store", "params": {
             "sub": "set", "key": "bench-key", "value": {"n": 1}, "ns": "bench"}},
         "expect_ok": True, "degraded": False,
         "note": "v1.0.0 家族：键值写入（落隔离 DATA_DIR 的 kit_store.db）"},
        {"id": "report", "action": "report",
         "args": {"action": "report", "params": {
             "sub": "table", "rows": [["a", "1"], ["b", "2"]], "columns": ["k", "v"]}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：表格组装"},
        {"id": "flow", "action": "flow",
         "args": {"action": "flow", "params": {
             "sub": "plan", "steps": [{"action": "calc", "params": {"expr": "1+1"}}]}},
         "expect_ok": True, "degraded": False, "note": "v1.0.0 家族：多步编排预演"},
    ]


#: 有 full 服务器等价工具、且**不会**真跑构建/不需要 sidecar 的 action 子集（用于 full 双块对照）。
def build_full_mapped_calls(fixture: dict[str, Path]) -> list[dict[str, Any]]:
    """11 个可安全映射到 full 23 工具服务器的调用（用于每次调用的 full 参考成本）。"""
    ws = str(fixture["project"])
    return [
        {"id": "capability", "tool": "capability", "args": {}},
        {"id": "verify", "tool": "status", "args": {"workspace": ws}},
        {"id": "diagnose", "tool": "reason", "args": {"mode": "failure", "text": _TRACEBACK}},
        {"id": "reason", "tool": "reason",
         "args": {"mode": "decision", "text": "选存储方案",
                  "options": ["sqlite", "json"], "criteria": ["简单", "性能"]}},
        {"id": "think", "tool": "think", "args": {"text": "要不要把存储从 JSON 换成 sqlite"}},
        {"id": "spec", "tool": "spec", "args": {"text": "做一个命令行待办工具，JSON 存储"}},
        {"id": "design", "tool": "design", "args": {"query": "深色数据看板 SaaS"}},
        {"id": "recall", "tool": "lesson", "args": {"action": "list"}},
        {"id": "context", "tool": "context", "args": {"action": "stats", "workspace": ws}},
        {"id": "bigproject", "tool": "bigproject_scale", "args": {"modules": 3}},
        {"id": "bridge", "tool": "bridge_status", "args": {}},
    ]


#: 路由用例（≥21）：中文任务文本 → 期望 top1 action。期望值来自 action 语义（ACTION_DOC §when），
#: 不是从 classify 反推；命中率按「输出首行 action == 期望」判定。
ROUTING_CASES: tuple[tuple[str, str], ...] = (
    ("帮我做一个命令行待办清单项目", "deliver"),
    ("这个改动会影响哪些文件", "bigproject"),
    ("以前修过类似的导入错误吗", "recall"),
    ("写个规格确认书", "spec"),
    ("能不能帮我把这个项目交付出来", "deliver"),
    ("帮我看看这个截图有没有对齐问题", "vision"),
    ("帮我把当前窗口截个屏", "computer"),
    ("Python 的 GIL 是什么", "research"),
    ("这个界面配色太丑，给我一套深色 UI 配色", "design"),
    ("帮我看看项目现在什么状态", "verify"),
    ("跑一下门禁验收", "verify"),
    ("这个报错 KeyError: 'user_id' 怎么排查", "diagnose"),
    ("A 和 B 选哪个，帮我权衡", "reason"),
    ("把推理步骤逐条展开讲讲", "think"),
    ("把刚才的决策记到账本里", "context"),
    ("上下文快满了，帮我重建上下文包", "context"),
    ("沉淀一下这次工程的经验", "learn"),
    ("经验库里搜一下导入报错", "learn"),
    ("精确算一下 12% 的 300 再加 0.1 是多少", "calc"),
    ("读一下 src/app.py 这个文件", "code"),
    ("解释一下这个函数做了什么", "code"),
    ("搜一下这段代码在哪个文件", "code"),
    ("你能做什么", "capability"),
    ("检查一下本机 sidecar 是否可用", "bridge"),
    ("这个工具怎么用", "help"),
    ("给这个数据看板选一套字体", "design"),
    # v0.7.0 新增：解包/解码/取证路由
    ("这段乱码是什么，帮我看看", "decode"),
    ("帮我解包这个压缩包看看里面有什么", "decode"),
    ("这串 base64 解不出来，帮我解码", "decode"),
    ("这个文件格式未知，帮我看看文件头", "decode"),
    ("这是什么壳，是不是 UPX", "decode"),
    # ---- v1.0.0 新增 11 个家族的路由用例（关键词来自 KIT_CONTRACT §5）----
    ("帮我把这个文件读出来看看前 20 行", "file"),
    ("列一下这个目录里有哪些文件", "file"),
    ("帮我统计一下这段文字的字数和行数", "text"),
    ("这个 json 帮我解析一下里面的字段", "data"),
    ("帮我发个 http 请求看看接口通不通", "net"),
    ("看一下现在内存占用和磁盘空间", "sys"),
    ("现在几点了，帮我算一下时区", "time"),
    ("这张图片的尺寸和格式是什么", "media"),
    ("提取一下这个 pdf 里的文本", "doc"),
    ("把这个值存一下，等下还要用", "store"),
    ("帮我生成一份周报", "report"),
    ("把这几步串起来依次执行", "flow"),
)


# ---------------------------------------------------------------------------
# 离线补丁（不联网 / 不起 sidecar）
# ---------------------------------------------------------------------------
def install_offline(runner: "Restorer") -> None:
    """把网络与 sidecar 变成"不可用"，用来验证诚实降级（不伪造成功）。"""
    import dah.bridge.client as client_mod  # noqa: PLC0415
    import dah.bridge.computer as computer_mod  # noqa: PLC0415
    import dah.bridge.slm as slm_mod  # noqa: PLC0415
    import dah.bridge.web as web_mod  # noqa: PLC0415
    import dah.paths as paths_mod  # noqa: PLC0415

    def unavailable(server: str, tool: str, **arguments: Any) -> dict[str, Any]:
        return {"ok": False, "unavailable": True,
                "error": f"{server} sidecar 不可用（bench 离线模式；--real-sidecars 可放开）",
                "data": {}, "raw": {}, "text": ""}

    def boom(*arguments: Any, **keywords: Any) -> Any:
        raise RuntimeError("sidecar 不可用（bench 离线模式）")

    def denied_connect(self: Any, address: Any, *rest: Any) -> Any:
        raise OSError(f"bench 禁止联网：拒绝连接 {address!r}")

    runner.set(paths_mod, "mcp_available", lambda name: False)
    runner.set(client_mod, "mcp_call", unavailable)
    runner.set(computer_mod, "mcp_call", unavailable)
    runner.set(slm_mod, "_call", boom)
    runner.set(web_mod, "research", boom)
    runner.set(web_mod, "web_search", boom)
    runner.set(web_mod, "web_fetch", boom)
    runner.set(socket.socket, "connect", denied_connect)


class Restorer:
    """记录被替换的属性，结束时一次性还原。"""

    def __init__(self) -> None:
        self._stack: list[tuple[Any, str, Any, bool]] = []

    def set(self, target: Any, attr: str, value: Any) -> None:
        had = hasattr(target, attr)
        self._stack.append((target, attr, getattr(target, attr, None), had))
        setattr(target, attr, value)

    def close(self) -> None:
        for target, attr, original, had in reversed(self._stack):
            try:
                if had:
                    setattr(target, attr, original)
                elif hasattr(target, attr):
                    delattr(target, attr)
            except Exception:  # noqa: BLE001 - 还原失败不该掩盖测量
                pass
        self._stack.clear()


# ---------------------------------------------------------------------------
# 调用与度量
# ---------------------------------------------------------------------------
def call_tool(server: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """走公开 MCP 入口执行一次 tools/call（真实信封代码路径）。"""
    started = time.perf_counter()
    response = server.dispatch({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })
    latency_ms = (time.perf_counter() - started) * 1000.0
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict):
        return {"error": f"tools/call 未返回 result: {json.dumps(response, ensure_ascii=False)[:200]}",
                "latency_ms": latency_ms}
    result["_latency_ms"] = latency_ms
    return result


def measure_group_call(server: Any, est: Callable[[str], int],
                       args: dict[str, Any]) -> dict[str, Any]:
    """测量一次 group 调用：单块文本 / tokens / 预算 / 副作用标记。"""
    try:
        result = call_tool(server, "dah", args)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "blocks": 0, "chars": 0, "est_tokens": 0}
    if "error" in result and "content" not in result:
        return {"error": str(result["error"]), "blocks": 0, "chars": 0, "est_tokens": 0}
    blocks = ta.text_blocks(result)
    text = "\n".join(blocks)
    head = ta.parse_head(text)
    budget = int(head.get("budget") or 0)
    tokens = est(text)
    return {
        "action": head.get("action", ""),
        "ok": head.get("status") == "ok",
        "status": head.get("status", ""),
        "format_ok": bool(head.get("format_ok")),
        "head": head.get("head", ""),
        "blocks": len(blocks),
        "chars": len(text),
        "est_tokens": tokens,
        "budget": budget,
        "tokens_ok": (tokens <= budget) if budget else False,
        "single_block": len(blocks) == 1,
        "no_structured_content": "structuredContent" not in result,
        "has_next": "下一步：" in text,
        "is_error": bool(result.get("isError")),
        "text_sha256_16": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
        "normalized_sha256_16": hashlib.sha256(
            normalize_text(text).encode("utf-8")).hexdigest()[:16],
        "text": text,
        "latency_ms": round(float(result.get("_latency_ms") or 0.0), 1),
        "error": "",
    }


def measure_full_call(server: Any, est: Callable[[str], int],
                      tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """测量一次 full 23 工具服务器的调用（summary + 完整 data JSON 两块）。"""
    try:
        result = call_tool(server, tool, args)
    except Exception as exc:  # noqa: BLE001
        return {"tool": tool, "error": f"{type(exc).__name__}: {exc}",
                "blocks": 0, "chars": 0, "est_tokens": 0}
    if "error" in result and "content" not in result:
        return {"tool": tool, "error": str(result["error"]), "blocks": 0, "chars": 0, "est_tokens": 0}
    blocks = ta.text_blocks(result)
    text = "\n".join(blocks)
    structured = result.get("structuredContent")
    return {
        "tool": tool,
        "blocks": len(blocks),
        "chars": len(text),
        "est_tokens": est(text),
        "is_error": bool(result.get("isError")),
        "structured_content_chars": len(ta.json_of(structured)) if structured is not None else 0,
        "latency_ms": round(float(result.get("_latency_ms") or 0.0), 1),
        "error": "",
    }


def normalize_text(text: str) -> str:
    """去掉延迟数字与 `log：` 行，用于正文级确定性比对。"""
    kept = [line for line in text.splitlines() if not line.startswith("log：")]
    return _LATENCY_RE.sub(r"\1<s>s", "\n".join(kept))


def _percentile(values: list[float], ratio: float) -> float:
    """最近秩百分位；空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def _median(values: list[float]) -> float:
    """中位数。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(float(ordered[middle]), 1)
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, 1)


# ---------------------------------------------------------------------------
# 各测量段
# ---------------------------------------------------------------------------
def schema_section(est: Callable[[str], int]) -> dict[str, Any]:
    """schema 成本：group / full × 默认分隔符 / 紧凑分隔符。"""
    import dah.mcp_server as full_module  # noqa: PLC0415
    import dah.toolgroup as toolgroup  # noqa: PLC0415

    def block(server: Any) -> dict[str, Any]:
        specs = server.tool_specs()
        default = json.dumps(specs, ensure_ascii=False)
        compact = json.dumps(specs, ensure_ascii=False, separators=(",", ":"))
        enum: list[str] = []
        try:
            enum = [str(item) for item in
                    specs[0]["inputSchema"]["properties"]["action"].get("enum") or []]
        except Exception:  # noqa: BLE001
            enum = []
        return {
            "tool_count": len(specs),
            "tool_names": [str(spec.get("name", "")) for spec in specs],
            "actions": len(enum),
            "action_enum": enum,
            "default": {"chars": len(default), "est_tokens": est(default)},
            "compact": {"chars": len(compact), "est_tokens": est(compact)},
        }

    group = block(toolgroup.build_server())
    full = block(full_module.build_server())
    savings = {
        key: {
            "chars": full[key]["chars"] - group[key]["chars"],
            "est_tokens": full[key]["est_tokens"] - group[key]["est_tokens"],
            "pct": round((full[key]["est_tokens"] - group[key]["est_tokens"])
                         / full[key]["est_tokens"] * 100.0, 1) if full[key]["est_tokens"] else 0.0,
        }
        for key in ("default", "compact")
    }
    budget = {
        "char_budget": 1400,
        "token_budget": 400,
        "chars": group["default"]["chars"],
        "est_tokens": group["default"]["est_tokens"],
        "chars_ok": group["default"]["chars"] <= 1400,
        "tokens_ok": group["default"]["est_tokens"] <= 400,
        "tokens_headroom": 400 - group["default"]["est_tokens"],
    }
    return {
        "group": group,
        "full": full,
        "savings": savings,
        "budget_check": budget,
        "serialization": "default=json.dumps(...,ensure_ascii=False)；compact=separators=(',',':')（线上形态）",
    }


def action_calls_section(server: Any, est: Callable[[str], int],
                         calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """31 个 action 各调用一次，保留 raw 结果。"""
    rows: list[dict[str, Any]] = []
    for spec in calls:
        measured = measure_group_call(server, est, spec["args"])
        row = {
            "id": spec["id"],
            "action_expected": spec["action"],
            "note": spec["note"],
            "expect_ok": spec["expect_ok"],
            "degraded": spec["degraded"],
            "args": spec["args"],
            "actual": measured,
        }
        failures: list[str] = []
        if measured.get("error"):
            failures.append(f"调用失败：{measured['error']}")
        else:
            if not measured["format_ok"]:
                failures.append(f"首行格式不符：{measured['head'][:80]!r}")
            if measured["action"] != spec["action"]:
                failures.append(f"action 不符：期望 {spec['action']}，实际 {measured['action']}")
            if spec["expect_ok"] is not None and measured["ok"] != spec["expect_ok"]:
                failures.append(f"ok 不符：期望 {spec['expect_ok']}，实际 {measured['ok']}")
            if not measured["single_block"]:
                failures.append(f"不是单块（blocks={measured['blocks']}）")
            if not measured["no_structured_content"]:
                failures.append("带了 structuredContent（契约禁止）")
            if measured["is_error"]:
                failures.append("isError=true（契约要求 ok=false 也走 is_error=false）")
            # 口径（AGENTS.md v1.0 第 4 条 / 契约 §3）：ok=true **不保证**有「下一步」行
            # （有后续才写，刻意的 token 节约）；ok=false 时**必须**有。
            if not measured["has_next"] and not measured["ok"]:
                failures.append("失败结果缺 `下一步：` 行（契约：失败必给下一步）")
            if not measured["tokens_ok"]:
                failures.append(f"超预算：{measured['est_tokens']} > {measured['budget']}")
        row["failures"] = failures
        row["pass"] = not failures
        # 诚实性观察（不算失败，单独统计）：依赖 sidecar 的 action 在无 sidecar 时报 ok=true
        row["reports_ok_while_degraded"] = bool(
            spec["degraded"] and measured.get("ok") is True and not measured.get("error"))
        rows.append(row)
    return rows


def warm_latency_section(server: Any, est: Callable[[str], int],
                         calls: list[dict[str, Any]], repeats: int) -> dict[str, Any]:
    """热态延迟：主测量跑完后重复调用（DB/缓存已就绪），用于 p50/p95 与单 action 耗时。"""
    per_action: list[dict[str, Any]] = []
    for spec in calls:
        samples: list[float] = []
        tokens: list[int] = []
        for _ in range(max(1, repeats)):
            measured = measure_group_call(server, est, spec["args"])
            if measured.get("error"):
                continue
            samples.append(float(measured["latency_ms"]))
            tokens.append(int(measured["est_tokens"]))
        per_action.append({
            "id": spec["id"],
            "repeats": len(samples),
            "latency_ms_p50": _median(samples),
            "latency_ms_p95": _percentile(samples, 0.95),
            "latency_ms_min": round(min(samples), 1) if samples else None,
            "latency_ms_max": round(max(samples), 1) if samples else None,
            "est_tokens_p50": _median([float(item) for item in tokens]),
        })
    all_samples = [item["latency_ms_p50"] for item in per_action if item["repeats"]]
    return {
        "repeats": repeats,
        "latency_p50_ms": _percentile(all_samples, 0.5),
        "latency_p95_ms": _percentile(all_samples, 0.95),
        "latency_max_ms": round(max(all_samples), 1) if all_samples else 0.0,
        "per_action": per_action,
        "note": "热态：主测量已完成，SQLite/缓存/模块导入开销被排除；冷态数字见 actions[].actual.latency_ms。",
    }


def full_mapped_section(full_server: Any, est: Callable[[str], int],
                        calls: list[dict[str, Any]],
                        group_rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """11 个可映射 action 的 full 双块成本 + 与 group 的逐项对比。"""
    rows: list[dict[str, Any]] = []
    for spec in calls:
        full = measure_full_call(full_server, est, spec["tool"], spec["args"])
        group = (group_rows.get(spec["id"]) or {}).get("actual") or {}
        row = {
            "id": spec["id"],
            "full_tool": spec["tool"],
            "full": full,
            "group": {"est_tokens": group.get("est_tokens", 0), "chars": group.get("chars", 0)},
        }
        if full.get("est_tokens") is not None and not full.get("error"):
            saved = int(full["est_tokens"]) - int(group.get("est_tokens") or 0)
            row["savings"] = {
                "est_tokens": saved,
                "pct": round(saved / full["est_tokens"] * 100.0, 1) if full["est_tokens"] else 0.0,
            }
        rows.append(row)
    return rows


def projection_section(schema: dict[str, Any], action_rows: list[dict[str, Any]],
                       mapped_rows: list[dict[str, Any]],
                       avg_group_latency: float) -> dict[str, Any]:
    """1/10/50 次请求投影：工具表（一次性）+ N × 每次调用输出。"""
    group_tokens = [int((row.get("actual") or {}).get("est_tokens") or 0) for row in action_rows]
    mapped_full = [int((row.get("full") or {}).get("est_tokens") or 0) for row in mapped_rows
                   if not (row.get("full") or {}).get("error")]
    group_per_call = round(sum(group_tokens) / len(group_tokens), 1) if group_tokens else 0.0
    full_per_call = round(sum(mapped_full) / len(mapped_full), 1) if mapped_full else 0.0
    group_table = schema["group"]["default"]["est_tokens"]
    full_table = schema["full"]["default"]["est_tokens"]
    rows: dict[str, Any] = {}
    for requests in (1, 10, 50):
        group_total = group_table + requests * group_per_call
        full_total = full_table + requests * full_per_call
        rows[str(requests)] = {
            "requests": requests,
            "group": {
                "tool_table_tokens": group_table,
                "call_output_tokens": round(requests * group_per_call),
                "total_tokens": round(group_total),
                "latency_ms": round(avg_group_latency * requests),
            },
            "full": {
                "tool_table_tokens": full_table,
                "call_output_tokens": round(requests * full_per_call),
                "total_tokens": round(full_total),
                "latency_ms": None,  # full 侧每次调用时延未在本脚本测量（口径见 caveats）
            },
            "savings": {
                "est_tokens": round(full_total - group_total),
                "pct": round((full_total - group_total) / full_total * 100.0, 1) if full_total else 0.0,
            },
        }
    return {
        "group_per_call_tokens": group_per_call,
        "full_per_call_tokens": full_per_call,
        "mapped_action_count": len(mapped_full),
        "group_action_count": len(group_tokens),
        "rows": rows,
    }


def routing_section(server: Any, est: Callable[[str], int],
                    cases: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    """路由 top1 命中率；同时记录是否触发「歧义/自动补上下文」。"""
    rows: list[dict[str, Any]] = []
    for text, expected in cases:
        measured = measure_group_call(server, est, {"task": text})
        actual = str(measured.get("action") or "")
        body = measured.get("text") or ""
        row = {
            "task": text,
            "expected": expected,
            "actual": actual,
            "ok": measured.get("ok"),
            "top1_hit": actual == expected,
            "est_tokens": measured.get("est_tokens", 0),
            "latency_ms": measured.get("latency_ms", 0),
            "ambiguous": ("有歧义" in body) or ("候选：" in body),
            "auto_context": ("自动补了上下文" in body) or ("没能从任务文本路由" in body),
            "no_route": "没能从任务文本路由" in body,
        }
        rows.append(row)
    hits = sum(1 for row in rows if row["top1_hit"])
    misses = [row for row in rows if not row["top1_hit"]]
    return {
        "cases": len(rows),
        "top1_hits": hits,
        "top1_accuracy": round(hits / len(rows) * 100.0, 1) if rows else 0.0,
        "misses": [{"task": row["task"], "expected": row["expected"], "actual": row["actual"]}
                   for row in misses],
        "ambiguous_count": sum(1 for row in rows if row["ambiguous"]),
        "auto_context_count": sum(1 for row in rows if row["auto_context"]),
        "no_route_count": sum(1 for row in rows if row["no_route"]),
        "rows": rows,
    }


def edge_routing_section(server: Any, est: Callable[[str], int]) -> dict[str, Any]:
    """歧义 / 完全没路由出的分支：验证是否 **自动补上下文**（v0.6 新特性）。

    为了让 `_boost_lines` 有东西可补，先往**隔离**经验库里沉淀 2 条经验（DAH_AUTOCAPTURE=0
    只关自动沉淀，不影响显式 learn capture；库在 data/bench/v2_data 内，真实库不动）。
    """
    seeds = [
        {"action": "learn",
         "params": {"sub": "capture", "task": "修复导入报错 ImportError: cannot import name",
                    "result": "ok", "task_type": "debug",
                    "notes": ["先看 sys.path 与循环导入", "用 python -c 最小复现"]}},
        {"action": "learn",
         "params": {"sub": "capture", "task": "历史文件改动影响面分析",
                    "result": "ok", "task_type": "analysis",
                    "notes": ["先列 changed 文件再算影响面"]}},
    ]
    seed_results = [measure_group_call(server, est, seed) for seed in seeds]

    cases = [
        ("帮我处理一下", "no_route", "没有任何关键词 → 应 ok=false 并引导用 dah_help/自动路由"),
        ("历史文件", "ambiguous", "code(1) 与 recall(1) 打平 → 应判歧义并给候选"),
        ("类似文件", "ambiguous", "code(1) 与 recall(1) 打平 → 应判歧义并给候选"),
    ]
    rows: list[dict[str, Any]] = []
    for text, kind, note in cases:
        measured = measure_group_call(server, est, {"task": text})
        body = str(measured.get("text") or "")
        # v0.6 的自动补上下文有两处可见信号：
        # 1) 歧义分支把命中项写进关键段：`· 相关上下文：[经验] ...`（实测）
        # 2) 完全没路由出且补到了东西时，next 追加「已按经验/账本自动补了上下文」
        supplement = ("相关上下文" in body) or ("自动补了上下文" in body)
        rows.append({
            "task": text,
            "kind": kind,
            "note": note,
            "ok": measured.get("ok"),
            "actual_action": measured.get("action"),
            "est_tokens": measured.get("est_tokens", 0),
            "ambiguous_flag": ("有歧义" in body) or ("候选：" in body),
            "no_route_flag": "没能从任务文本路由" in body,
            "context_supplement_detected": supplement,
            "context_supplement_signal": (
                "关键段「相关上下文」" if "相关上下文" in body
                else ("next「已按经验/账本自动补了上下文」" if "自动补了上下文" in body else "")),
            "has_experience_hint": ("经验" in body) or ("命中" in body),
            "next_line": next((line for line in body.splitlines()
                               if line.startswith("下一步：")), ""),
        })
    return {
        "seed_captures": [{"ok": item.get("ok"), "est_tokens": item.get("est_tokens")}
                          for item in seed_results],
        "cases": rows,
        "no_route_detected": sum(1 for row in rows if row["no_route_flag"]),
        "ambiguous_detected": sum(1 for row in rows if row["ambiguous_flag"]),
        "context_supplement_verified": sum(1 for row in rows if row["context_supplement_detected"]),
        "note": "先显式 learn capture 2 条经验（隔离库），再验证两个分支。"
                "补上下文是**按相关性**触发的：只有任务文本与经验匹配时才补"
                "（实测「历史文件」补到了「相关上下文：[经验] 历史文件改动影响面分析」，「类似文件/帮我处理一下」没有匹配项所以不补）。",
    }


def determinism_section(first: list[dict[str, Any]], second: list[dict[str, Any]],
                        routing_first: dict[str, Any],
                        routing_second: dict[str, Any]) -> dict[str, Any]:
    """两次运行：action/ok/hash 一致 + 正文一致（去延迟与 log 行）。"""
    base = {row["id"]: row for row in first}
    action_mismatch: list[str] = []
    hash_mismatch: list[str] = []
    text_mismatch: list[str] = []
    text_excluded: list[str] = []
    for row in second:
        reference = base.get(row["id"])
        if reference is None:
            action_mismatch.append(f"{row['id']}: 仅第二轮出现")
            continue
        left, right = reference["actual"], row["actual"]
        if (left.get("action"), left.get("ok")) != (right.get("action"), right.get("ok")):
            action_mismatch.append(
                f"{row['id']}: 轮1 {(left.get('action'), left.get('ok'))} vs 轮2 {(right.get('action'), right.get('ok'))}")
        if left.get("text_sha256_16") != right.get("text_sha256_16"):
            hash_mismatch.append(row["id"])
        if row["id"] in TEXT_STATEFUL_ACTIONS:
            if row["id"] not in text_excluded:
                text_excluded.append(row["id"])
            continue
        if left.get("normalized_sha256_16") != right.get("normalized_sha256_16"):
            text_mismatch.append(row["id"])
    route_first = {(row["task"]): row["actual"] for row in routing_first["rows"]}
    route_mismatch = [row["task"] for row in routing_second["rows"]
                      if route_first.get(row["task"]) != row["actual"]]
    return {
        "runs": 2,
        "action_ok_deterministic": not action_mismatch,
        "action_ok_mismatches": action_mismatch,
        "raw_text_hash_deterministic": not hash_mismatch,
        "raw_text_hash_mismatch_ids": hash_mismatch,
        "text_normalized_deterministic": not text_mismatch,
        "text_normalized_mismatch_ids": text_mismatch,
        "text_excluded_ids": text_excluded,
        "routing_deterministic": not route_mismatch,
        "routing_mismatches": route_mismatch,
        "note": "raw_text_sha256 含延迟数字与 log 绝对路径，必然不同（无信息量，仅登记）；"
                "判定看 normalized_sha256（去掉延迟数字与 log 行）；"
                f"正文比对排除进程内有状态的 action：{sorted(TEXT_STATEFUL_ACTIONS)}（research 失败后 90s 冷却）。"
                "契约只要求 action/ok 一致。",
    }


def micro_latency_section(server: Any, est: Callable[[str], int],
                          fixture: dict[str, Path]) -> dict[str, Any]:
    """新 action / 重点 action 的单次耗时（多次取中位）。"""
    code_root = str(fixture["code_root"])
    ws = str(fixture["project"])
    cases = [
        ("code(map)", {"action": "code", "params": {"sub": "map", "workspace": code_root}}),
        ("code(explain)", {"action": "code",
                           "params": {"sub": "explain", "workspace": code_root, "path": "src/app.py",
                                      "symbol": "summarize"}}),
        ("calc", {"action": "calc", "params": {"expr": "12% * 300 + 0.1"}}),
        ("learn(search)", {"action": "learn", "params": {"sub": "search", "query": "导入报错"}}),
        ("context(boost)", {"action": "context", "params": {"sub": "boost", "query": "导入报错",
                                                            "workspace": ws}}),
    ]
    rows: list[dict[str, Any]] = []
    for label, args in cases:
        timings: list[float] = []
        tokens: list[int] = []
        ok_flags: list[bool] = []
        errors: list[str] = []
        for _ in range(MICRO_REPEATS):
            measured = measure_group_call(server, est, args)
            if measured.get("error"):
                errors.append(measured["error"])
                continue
            timings.append(float(measured["latency_ms"]))
            tokens.append(int(measured["est_tokens"]))
            ok_flags.append(bool(measured["ok"]))
        rows.append({
            "label": label,
            "repeats": len(timings),
            "latency_ms_median": _median(timings),
            "latency_ms_min": round(min(timings), 1) if timings else None,
            "latency_ms_max": round(max(timings), 1) if timings else None,
            "est_tokens_median": _median([float(item) for item in tokens]),
            "ok_all": all(ok_flags) if ok_flags else False,
            "errors": errors[:2],
        })
    return {"repeats": MICRO_REPEATS, "rows": rows}


def aggregate_actions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """31 个 action 的 token 分布与预算/格式合规汇总。"""
    measured = [row["actual"] for row in rows if not row["actual"].get("error")]
    tokens = [int(item["est_tokens"]) for item in measured]
    latencies = [float(item["latency_ms"]) for item in measured]
    over = [row["id"] for row in rows
            if not row["actual"].get("error") and not row["actual"].get("tokens_ok", True)]
    failed = [row["id"] for row in rows if not row["pass"]]
    degraded = [row["id"] for row in rows if row["degraded"]]
    return {
        "actions_measured": len(rows),
        "actions_called_ok": len(measured),
        "failed": failed,
        "pass_rate": round((len(rows) - len(failed)) / len(rows) * 100.0, 1) if rows else 0.0,
        "tokens_median": _median([float(item) for item in tokens]),
        "tokens_p95": _percentile([float(item) for item in tokens], 0.95),
        "tokens_max": max(tokens) if tokens else 0,
        "tokens_min": min(tokens) if tokens else 0,
        "tokens_total": sum(tokens),
        "over_budget_count": len(over),
        "over_budget_ids": over,
        "single_block_all": all(item.get("single_block") for item in measured),
        "no_structured_content_all": all(item.get("no_structured_content") for item in measured),
        "format_ok_all": all(item.get("format_ok") for item in measured),
        "degraded_actions": degraded,
        "degraded_honest": [row["id"] for row in rows
                            if row["degraded"] and row["actual"].get("ok") is False],
        "degraded_reports_ok": [row["id"] for row in rows
                                if row.get("reports_ok_while_degraded")],
        "latency_p50_ms": _percentile(latencies, 0.5),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "latency_max_ms": round(max(latencies), 1) if latencies else 0.0,
    }


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
def fmt(value: Any) -> str:
    """千分位整数。"""
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return str(value)


def render_comparison(report: dict[str, Any]) -> list[str]:
    """v0.5 → v1.0 关键对比表。"""
    schema = report["schema"]
    agg = report["aggregate"]
    routing = report["routing"]
    v5 = V05_BASELINE
    lines = ["## v0.5 → v1.0 对比", "",
             "| 指标 | v0.5.0（16 action） | v1.0.0（31 action） | 变化 |",
             "|---|---|---|---|"]
    g_chars = schema["group"]["default"]["chars"]
    g_tokens = schema["group"]["default"]["est_tokens"]
    lines.append(f"| group schema chars | {fmt(v5['group_schema_chars'])} | {fmt(g_chars)} | "
                 f"{g_chars - v5['group_schema_chars']:+,} |")
    lines.append(f"| group schema est_tokens | {fmt(v5['group_schema_tokens'])} | {fmt(g_tokens)} | "
                 f"{g_tokens - v5['group_schema_tokens']:+,} |")
    lines.append(f"| canonical action 数 | {v5['group_actions']} | {schema['group']['actions']} | "
                 f"{schema['group']['actions'] - v5['group_actions']:+,} |")
    lines.append(f"| 单次调用 tokens 中位 | {fmt(v5['group_call_median_tokens'])} | "
                 f"{fmt(agg['tokens_median'])} | {agg['tokens_median'] - v5['group_call_median_tokens']:+.1f} |")
    lines.append(f"| 单次调用 tokens 最大 | {fmt(v5['group_call_max_tokens'])} | "
                 f"{fmt(agg['tokens_max'])} | {agg['tokens_max'] - v5['group_call_max_tokens']:+,} |")
    lines.append(f"| 延迟 p50 (ms) | {v5['group_latency_p50_ms']} | {agg['latency_p50_ms']} | "
                 f"{agg['latency_p50_ms'] - v5['group_latency_p50_ms']:+.1f} |")
    lines.append(f"| schema 相对 full 节省 | {fmt(v5['schema_saved_tokens'])} tok "
                 f"({v5['schema_saved_pct']}%) | {fmt(schema['savings']['default']['est_tokens'])} tok "
                 f"({schema['savings']['default']['pct']}%) | — |")
    lines.append(f"| 路由 top1 命中率 | 未测 | {routing['top1_accuracy']}%"
                 f"（{routing['top1_hits']}/{routing['cases']}） | 新增指标 |")
    lines.append("")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    """终端摘要（markdown）。"""
    schema = report["schema"]
    agg = report["aggregate"]
    routing = report["routing"]
    det = report["determinism"]
    env = report["env"]
    lines = ["# DAH 工具组 v1.0.0 审计与基准", ""]
    lines.append(f"版本 {env['version']} ｜ toolgroup 快照 {env['toolgroup_snapshot']['size']}B/"
                 f"{env['toolgroup_snapshot']['sha256']} ｜ 隔离数据目录 `{env['isolation']['data_dir']}` ｜ "
                 f"DAH_AUTOCAPTURE={env['isolation']['autocapture']}")
    lines.append(f"真实经验库 {env['real_experag_db']['label']}"
                 + ("（测量前后指纹一致，未被改动）" if env.get("real_experag_db_unchanged") else "（指纹变化，需核查！）"))
    lines.append("")

    lines += ["## 1. schema 成本",
              "",
              "| 形态 | 工具数 | action 数 | 默认分隔符 chars/tokens | 紧凑(线上) chars/tokens |",
              "|---|---|---|---|---|"]
    for label, block in (("group", schema["group"]), ("full", schema["full"])):
        action_cell = str(block["actions"]) if block["actions"] else "—（每个工具独立 action）"
        lines.append(f"| {label} | {block['tool_count']} | {action_cell} | "
                     f"{fmt(block['default']['chars'])} / {fmt(block['default']['est_tokens'])} | "
                     f"{fmt(block['compact']['chars'])} / {fmt(block['compact']['est_tokens'])} |")
    sav = schema["savings"]["default"]
    sav_c = schema["savings"]["compact"]
    lines.append(f"\n节省：默认口径 **{fmt(sav['est_tokens'])} tok（{sav['pct']}%）**；"
                 f"线上紧凑口径 {fmt(sav_c['est_tokens'])} tok（{sav_c['pct']}%）")
    budget = schema["budget_check"]
    lines.append(f"契约预算（≤1,400 chars / ≤400 tok）：chars {fmt(budget['chars'])} "
                 f"{'✅' if budget['chars_ok'] else '❌'} ｜ tokens {fmt(budget['est_tokens'])} "
                 f"{'✅' if budget['tokens_ok'] else '❌'}（余量 {budget['tokens_headroom']:+d} tok）")
    lines.append("")

    lines += ["## 2. 31 个 action 单次调用", "",
              "| action | ok | tokens | block | 预算 | 延迟ms | 备注 |",
              "|---|---|---|---|---|---|---|"]
    for row in report["actions"]:
        actual = row["actual"]
        mark = "✅" if row["pass"] else "❌"
        note = row["note"] + ("（degraded：依赖 sidecar）" if row["degraded"] else "")
        lines.append(f"| `{row['id']}` | {mark} {'ok' if actual.get('ok') else 'fail'} | "
                     f"{fmt(actual.get('est_tokens'))} | {actual.get('blocks')} | "
                     f"{'✓' if actual.get('tokens_ok') else '✗'} | {actual.get('latency_ms')} | {note} |")
    lines += ["", f"- 分布：中位 **{fmt(agg['tokens_median'])}** ／ p95 {fmt(agg['tokens_p95'])} ／ "
                  f"最大 **{fmt(agg['tokens_max'])}** ／ 合计 {fmt(agg['tokens_total'])} tokens",
              f"- 超预算 **{agg['over_budget_count']}** 条"
              + (f"（{', '.join(agg['over_budget_ids'])}）" if agg["over_budget_ids"] else ""),
              f"- 单块文本 {'✅' if agg['single_block_all'] else '❌'} ｜ "
              f"无 structuredContent {'✅' if agg['no_structured_content_all'] else '❌'} ｜ "
              f"格式合规 {'✅' if agg['format_ok_all'] else '❌'}",
              f"- 降级如实：{', '.join(agg['degraded_honest']) or '无'}"
              f"（{len(agg['degraded_honest'])}/{len(agg['degraded_actions'])} 个依赖 sidecar 的 action 返回 ok=false）",
              (f"- ⚠ 降级但 header 报 ok=true：{', '.join(agg['degraded_reports_ok'])}"
               f"（结论正文如实写了不可用/无证据，但 ok 标志不诚实，下游按 ok 判断会误认为已完成）"
               if agg.get("degraded_reports_ok") else "- 降级时 ok 标志全部为 false ✅"),
              f"- 任务通过率 {agg['pass_rate']}%（{agg['actions_measured'] - len(agg['failed'])}"
              f"/{agg['actions_measured']}）" + (f"；失败：{', '.join(agg['failed'])}" if agg["failed"] else ""),
              ""]

    lines += ["## 3. 路由 top1 命中率", "",
              f"- **{routing['top1_accuracy']}%**（{routing['top1_hits']}/{routing['cases']} 条中文任务）",
              f"- 歧义触发 {routing['ambiguous_count']} 条 ｜ 自动补上下文 {routing['auto_context_count']} 条 ｜ "
              f"完全没路由出 {routing['no_route_count']} 条"]
    if routing["misses"]:
        lines.append("- 未命中：")
        for item in routing["misses"]:
            lines.append(f"  - 「{item['task']}」期望 `{item['expected']}`, 实际 `{item['actual']}`")
    edge = report.get("edge_routing") or {}
    if edge.get("cases"):
        lines += ["", "### 歧义 / 无法路由分支（自动补上下文验证）", "",
                  "| 输入 | 类型 | ok | 判定 action | 无路由 | 歧义 | 补了上下文 |",
                  "|---|---|---|---|---|---|---|"]
        for row in edge["cases"]:
            lines.append(f"| 「{row['task']}」 | {row['kind']} | "
                         f"{'ok' if row['ok'] else 'fail'} | {row['actual_action'] or '—'} | "
                         f"{'✓' if row['no_route_flag'] else '—'} | "
                         f"{'✓' if row['ambiguous_flag'] else '—'} | "
                         f"{'✓ ' + row['context_supplement_signal'] if row['context_supplement_detected'] else '—'} |")
        lines.append(f"- 种子经验（learn capture）成功 {sum(1 for item in (edge.get('seed_captures') or []) if item.get('ok'))}"
                     f"/{len(edge.get('seed_captures') or [])}；歧义分支命中 "
                     f"{edge['ambiguous_detected']}/3 ｜ 无路由 {edge['no_route_detected']}/3 ｜ "
                     f"实际补到上下文 {edge['context_supplement_verified']}/3"
                     "（按相关性触发：无匹配经验时不补，属正确行为）")
    lines.append("")

    lines += ["## 4. 延迟", "",
              f"- 热态（每个 action 重复 {report['warm_latency']['repeats']} 次取 p50，再聚合）："
              f"p50 **{report['warm_latency']['latency_p50_ms']}ms** ／ "
              f"p95 {report['warm_latency']['latency_p95_ms']}ms ／ "
              f"max {report['warm_latency']['latency_max_ms']}ms",
              "- 冷态（预热轮首调，含建库/建索引/失败冷却）："
              + "、".join(f"{name} {value}ms" for name, value in
                          sorted((report.get("cold_latency") or {}).items(),
                                 key=lambda item: -(item[1] or 0))[:4]),
              ""]
    warm = report["warm_latency"]["per_action"]
    if warm:
        lines += ["| action | 热态 p50 ms | 热态 max ms | 冷态首调 ms |", "|---|---|---|---|"]
        cold = report.get("cold_latency") or {}
        for row in warm:
            lines.append(f"| `{row['id']}` | {row['latency_ms_p50']} | {row['latency_ms_max']} | "
                         f"{cold.get(row['id'])} |")
        lines.append("")
    micro = report["micro_latency"]["rows"]
    if micro:
        lines += ["", "| 重点 action | 重复 | p50 ms | min/max ms | tokens 中位 | 全 ok |",
                  "|---|---|---|---|---|---|"]
        for row in micro:
            lines.append(f"| {row['label']} | {row['repeats']} | {row['latency_ms_median']} | "
                         f"{row['latency_ms_min']} / {row['latency_ms_max']} | "
                         f"{fmt(row['est_tokens_median'])} | {'✅' if row['ok_all'] else '❌'} |")
    lines.append("")

    projection = report["projection"]
    lines += ["## 5. 投影（工具表 + N × 每次调用输出）", "",
              f"每次调用输出均值：group {projection['group_per_call_tokens']} tokens"
              f"（{projection['group_action_count']} 个 action）｜ "
              f"full {projection['full_per_call_tokens']} tokens"
              f"（{projection['mapped_action_count']} 个可映射 action）", "",
              "| 请求数 | group tokens | full tokens | 节省 | 节省% | group 时延 ms |",
              "|---|---|---|---|---|---|"]
    for key in ("1", "10", "50"):
        row = projection["rows"][key]
        lines.append(f"| {row['requests']} | {fmt(row['group']['total_tokens'])} | "
                     f"{fmt(row['full']['total_tokens'])} | {fmt(row['savings']['est_tokens'])} | "
                     f"{row['savings']['pct']}% | {fmt(row['group']['latency_ms'])} |")
    lines.append("")

    lines += ["## 6. 确定性", "",
              f"- action/ok 一致：{'✅' if det['action_ok_deterministic'] else '❌ ' + ', '.join(det['action_ok_mismatches'])}",
              f"- 去噪正文 sha256 一致（去延迟/log 行）："
              f"{'✅' if det['text_normalized_deterministic'] else '❌ ' + ', '.join(det['text_normalized_mismatch_ids'])}",
              f"- 路由一致：{'✅' if det['routing_deterministic'] else '❌ ' + ', '.join(det['routing_mismatches'])}",
              f"- 原始 sha256 一致：{'✅' if det['raw_text_hash_deterministic'] else '❌ 全部不同（预期：含延迟数字与 log 绝对路径）'}",
              ]
    if det.get("text_excluded_ids"):
        lines.append(f"- 正文比对排除（进程内有状态）：{', '.join(det['text_excluded_ids'])}"
                     "（research 失败后进入 90s 冷却，文案从「不可用(RuntimeError)」变「冷却中」）")
    lines.append("")
    lines += render_comparison(report)
    if report.get("errors"):
        lines += ["## 异常", ""] + [f"- {item}" for item in report["errors"]] + [""]
    if report.get("caveats"):
        lines += ["## 口径与假设", ""] + [f"- {item}" for item in report["caveats"]] + [""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
CAVEATS = (
    "**口径变更（v1.0 起）**：`下一步：` 行在 ok=True 时**不强制**（设计选择：成功路径补一行「下一步：无」"
    "是纯 token 浪费）；ok=False 时**必须**有。断言已按此口径（原断言要求所有结果都有 next）。",
    "est_tokens 是字符级估算（cjk*1 + 非cjk/3.6），不是真实分词器计数；只用于同口径对比。",
    "group 侧 31 个 action 全部实测；full 侧只对 11 个『有等价工具且不触发真实构建/不需要 sidecar』的 "
    "action 实测双块成本（deliver 会真跑构建、research/vision/computer 在 full 下依赖 sidecar、"
    "code/calc/learn 是 v0.6 新增在 full 里没有等价工具），故 full 每次调用均值只代表这个子集。",
    "fixture 是最小合成工作区：隔离库为空时 recall/learn/context 的输出偏小，真实库会更大（这是保守值）。",
    "投影里的时延按 group 实测 p50 × N 线性放大，未考虑真实网络/模型侧排队，仅作量级参考。",
    "延迟是单机单进程顺序调用的墙钟时间（Windows / Python 3.12.3），不可跨机器比较。",
    "无 sidecar 时 research/vision/computer 一律返回 ok=false 并标 degraded=true（3/3 如实降级）。"
    "注意：research 早期快照（42ba3fb5）曾返回 ok=true + 正文写「没查到可靠依据」，"
    "最终快照（8aa136a4）已改为 ok=false。",
)


def build_report(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """执行全部测量，返回 (报告, 退出码)。"""
    import platform  # noqa: PLC0415

    os.environ.setdefault("DAH_AUTOCAPTURE", "0")
    isolation = setup_isolation()
    real_db_before = real_experag_digest()

    import dah  # noqa: PLC0415
    import dah.mcp_server as full_module  # noqa: PLC0415
    import dah.toolgroup as toolgroup  # noqa: PLC0415

    est, est_source = ta.resolve_est_tokens()
    fixture = make_fixture(V2_DATA_DIR / "fixture")
    action_specs = build_action_calls(fixture)

    server = toolgroup.build_server()
    full_server = full_module.build_server()
    reporting: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": "real-sidecars" if args.real_sidecars else "offline(禁网+禁sidecar)",
        "env": {
            "python": platform.python_version(),
            "version": str(getattr(dah, "__version__", "?")),
            "toolgroup_version": str(getattr(toolgroup, "TOOLGROUP_VERSION", "?")),
            "est_tokens_source": est_source,
            "isolation": isolation,
            "toolgroup_snapshot": ta.file_snapshot(REPO_ROOT / "dah" / "toolgroup.py"),
            "mcp_server_snapshot": ta.file_snapshot(REPO_ROOT / "dah" / "mcp_server.py"),
            "real_experag_db": dict(real_db_before, label=(
                f"{real_db_before.get('size')}B/{real_db_before.get('sha256_16')}"
                if real_db_before.get("exists") else "不存在")),
        },
        "errors": [],
        "caveats": list(CAVEATS),
        # 口径变更显式登记到 JSON，便于与旧报告区分（v1.0 起 ok=True 不强制 next）
        "next_policy": {
            "ok_true_next_required": False,
            "ok_false_next_required": True,
            "note": "口径变更：v1.0 起 ok=True 不强制 `下一步：` 行（省 token），ok=False 必须有；"
                    "本 bench 的断言已按此口径。",
        },
    }

    runner = Restorer()
    try:
        if not args.real_sidecars:
            install_offline(runner)

        reporting["schema"] = schema_section(est)

        # 预热轮：把建库/建索引/失败冷却等**一次性状态**先跑掉，
        # 这一轮的时延就是"冷态首调"；后面的两轮才是可比的"热态"。
        warmup = action_calls_section(server, est, action_specs)
        reporting["cold_latency"] = {
            row["id"]: row["actual"].get("latency_ms") for row in warmup
            if not row["actual"].get("error")
        }

        # 第 1 轮（热态）
        actions_first = action_calls_section(server, est, action_specs)
        # 第 2 轮（热态，确定性）：**紧接**第 1 轮跑，保证两轮之间没有状态写入
        # （路由用例里「沉淀一下这次工程的经验」会真的 learn capture 写隔离库，
        #   所以路由必须放在两轮 action 之后，否则 learn(search) 的两轮输出会不同）
        actions_second: list[dict[str, Any]] = []
        for _ in range(max(1, args.runs) - 1):
            actions_second = action_calls_section(server, est, action_specs)
        # 路由：两轮（路由本身只依赖 classify + 经验库，不影响 action 轮次的可比性）
        routing_first = routing_section(server, est, ROUTING_CASES)
        routing_second: dict[str, Any] = {"rows": []}
        for _ in range(max(1, args.runs) - 1):
            routing_second = routing_section(server, est, ROUTING_CASES)

        reporting["determinism"] = (
            determinism_section(actions_first, actions_second, routing_first, routing_second)
            if actions_second else
            {"runs": 1, "action_ok_deterministic": None,
             "note": "只跑了 1 轮，确定性未验证"}
        )
    finally:
        runner.close()

    reporting["actions"] = actions_first
    reporting["routing"] = routing_first
    reporting["aggregate"] = aggregate_actions(actions_first)

    group_rows = {row["id"]: row for row in actions_first}
    mapped = build_full_mapped_calls(fixture)
    mapped_rows = full_mapped_section(full_server, est, mapped, group_rows)
    reporting["full_mapped_calls"] = mapped_rows
    measured_full = [row for row in mapped_rows
                     if row["full"].get("est_tokens") and not row["full"].get("error")]
    reporting["full_mapped_summary"] = {
        "mapped_actions": len(mapped_rows),
        "measured": len(measured_full),
        "full_total_est_tokens": sum(int(row["full"]["est_tokens"]) for row in measured_full),
        "group_total_est_tokens": sum(int(row["group"]["est_tokens"]) for row in measured_full),
        "full_median_est_tokens": _median([float(row["full"]["est_tokens"]) for row in measured_full]),
        "group_median_est_tokens": _median([float(row["group"]["est_tokens"]) for row in measured_full]),
    }
    if measured_full:
        total_full = sum(int(row["full"]["est_tokens"]) for row in measured_full)
        total_group = sum(int(row["group"]["est_tokens"]) for row in measured_full)
        reporting["full_mapped_summary"]["saved_est_tokens"] = total_full - total_group
        reporting["full_mapped_summary"]["saved_pct"] = round(
            (total_full - total_group) / total_full * 100.0, 1) if total_full else 0.0

    reporting["projection"] = projection_section(
        reporting["schema"], actions_first, mapped_rows,
        float(reporting["aggregate"]["latency_p50_ms"]))
    reporting["micro_latency"] = micro_latency_section(server, est, fixture)
    # 边缘路由段会往隔离经验库写种子经验，放在确定性 pass 之后跑，避免干扰两轮比对
    reporting["edge_routing"] = edge_routing_section(server, est)
    reporting["warm_latency"] = warm_latency_section(server, est, action_specs, args.latency_repeats)
    reporting["aggregate"]["latency_p50_ms"] = reporting["warm_latency"]["latency_p50_ms"]
    reporting["aggregate"]["latency_p95_ms"] = reporting["warm_latency"]["latency_p95_ms"]
    reporting["aggregate"]["latency_max_ms"] = reporting["warm_latency"]["latency_max_ms"]
    reporting["aggregate"]["latency_scope"] = "warm（热态 p50 的中位数聚合；冷态见 actions[].actual.latency_ms）"

    real_db_after = real_experag_digest()
    reporting["env"]["real_experag_db_after"] = real_db_after
    reporting["env"]["real_experag_db_unchanged"] = (
        real_db_before.get("sha256_16") == real_db_after.get("sha256_16")
        and real_db_before.get("size") == real_db_after.get("size"))

    exit_code = 0
    if reporting["aggregate"]["failed"]:
        exit_code = 1
    if reporting["determinism"].get("action_ok_deterministic") is False:
        exit_code = 1
    if not reporting["env"]["real_experag_db_unchanged"]:
        exit_code = 1
        reporting["errors"].append("真实经验库指纹发生变化（隔离失败），请核查！")
    return reporting, exit_code


def split_artifacts(report: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """把报告拆成 token_audit_v2.json（token 账本）与 toolgroup_v2.json（行为基准）。"""
    audit = {
        "generated_at": report["generated_at"],
        "version": report["env"]["version"],
        "mode": report["mode"],
        "env": {key: value for key, value in report["env"].items()
                if key in ("python", "toolgroup_version", "est_tokens_source", "isolation",
                           "toolgroup_snapshot", "mcp_server_snapshot", "real_experag_db",
                           "real_experag_db_after", "real_experag_db_unchanged", "version")},
        "schema": report["schema"],
        "actions": [{"id": row["id"], "action": row["action_expected"],
                     "est_tokens": row["actual"].get("est_tokens"),
                     "chars": row["actual"].get("chars"),
                     "budget": row["actual"].get("budget"),
                     "tokens_ok": row["actual"].get("tokens_ok"),
                     "ok": row["actual"].get("ok"),
                     "degraded": row["degraded"]}
                    for row in report["actions"]],
        "actions_summary": report["aggregate"],
        "full_mapped_calls": report["full_mapped_calls"],
        "full_mapped_summary": report["full_mapped_summary"],
        "projection": report["projection"],
        "v05_baseline": V05_BASELINE,
        "caveats": report["caveats"],
    }
    bench = {
        "generated_at": report["generated_at"],
        "version": report["env"]["version"],
        "mode": report["mode"],
        "env": audit["env"],
        "actions": [{"id": row["id"], "action_expected": row["action_expected"],
                     "expect_ok": row["expect_ok"], "degraded": row["degraded"],
                     "note": row["note"], "args": row["args"],
                     "actual": {key: value for key, value in row["actual"].items() if key != "text"},
                     "failures": row["failures"], "pass": row["pass"]}
                    for row in report["actions"]],
        "aggregate": report["aggregate"],
        "cold_latency_ms": report.get("cold_latency") or {},
        "next_policy": report.get("next_policy") or {},
        "routing": report["routing"],
        "edge_routing": report.get("edge_routing") or {},
        "determinism": report["determinism"],
        "warm_latency": report["warm_latency"],
        "micro_latency": report["micro_latency"],
        "caveats": report["caveats"],
    }
    return audit, bench


def main(argv: list[str] | None = None) -> int:
    """入口：测量 → 打印摘要 →（--json）落盘两个 JSON。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(
        prog="python scripts/bench_toolgroup_v2.py",
        description="DAH 工具组 v0.7.0（20 action）token 审计与行为基准",
    )
    parser.add_argument("--json", action="store_true", help="落盘两个 JSON 产物")
    parser.add_argument("--real-sidecars", action="store_true",
                        help="使用本机真实 sidecar/联网（默认禁网，验证诚实降级）")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="确定性对比轮数（默认 2）")
    parser.add_argument("--latency-repeats", type=int, default=3,
                        help="热态延迟每个 action 重复次数（默认 3）")
    args = parser.parse_args(argv)

    setup_isolation()  # 先隔离再打印，避免打印到 None
    print(f"[v2] 隔离数据目录：{V2_DATA_DIR}（DAH_AUTOCAPTURE={os.environ.get('DAH_AUTOCAPTURE')}）",
          file=sys.stderr)
    try:
        report, exit_code = build_report(args)
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：打印真实错误
        print(f"[v2] 测量失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(render_markdown(report))
    if args.json:
        BENCH_DIR.mkdir(parents=True, exist_ok=True)
        audit, bench = split_artifacts(report)
        AUDIT_JSON.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        BENCH_JSON.write_text(json.dumps(bench, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n[v2] 已写入：{AUDIT_JSON}（{AUDIT_JSON.stat().st_size}B）、"
              f"{BENCH_JSON}（{BENCH_JSON.stat().st_size}B）", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
