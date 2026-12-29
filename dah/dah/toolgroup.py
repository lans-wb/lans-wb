"""DAH 工具组（token 优先）：把 23 个能力压成 2 个 MCP 工具，供 DSH 优先委派。

为什么这样设计（token 经济学）：

- 旧形态 `dah.mcp_server` 注册 23 个工具 → DSH 一旦披露就是 12,590 chars ≈ 4,510 est tokens
  常驻系统提示；本模块只有 2 个工具（`dah` + `dah_help`），schema 约 1.0k chars ≈ 300 tokens。
- 旧形态每次调用返回 **两块文本**（`summary` + 完整 `data` JSON，见
  `dah.mcp.protocol.text_result`），大结果（run/gate/research/reason）会把上下文撑爆；
  本模块只返回 **一块** 文本，且受 `budget_tokens`（默认 600）硬约束，超了裁剪并落盘完整版。
- 完成率靠三件事：`task` 自动路由（说人话就能用）、`deliver` 一键交付（spec→plan→生成→
  门禁→报告）、失败/缺参给结构化 `下一步`（绝不假装成功）。

入口：`python -m dah.toolgroup`（stdio MCP；`--list-tools` / `--version` / `--selftest`）。

v1.0 起多了一层 `dah.kit`：老 20 个 action 原样保留，另加 11 个能力家族（文件/文本/数据/网络/
系统/时间/媒体/文档/存储/报告/多步编排）。家族元数据（`Spec`）是单一事实来源：schema 的 enum、
`dah_help` 目录、自动路由关键词、`capability` 报告全部由注册表生成 → 31 个 action 仍是约 400 token。

契约：`docs/TOOLGROUP.md`（老 20 action 规格）+ `docs/TOOLBOX.md`（kit 家族层）+ `docs/KIT_CONTRACT.md`；
测试 `tests/test_toolgroup.py` + `tests/test_toolgroup_v2.py` + `tests/test_decode_toolgroup.py`
+ `tests/test_kit_contract.py`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any, Callable

from . import __version__ as VERSION
from . import kit
from . import mcp_server as full
from . import paths, util
from .kit.timeops import schedule_signal
from .mcp.protocol import prop, text_result
from .mcp.server_core import MCPServer

#: DSH 侧 serverName: dah → 工具前缀 mcp__dah__*
SERVER_NAME = "dah"

#: 工具组版本（与 dah 包版本一致，便于 DSH/测试断言）
TOOLGROUP_VERSION = VERSION

#: logs 目录（绝对路径会写进结果的 `log：` 行，供 DSH 按需读完整结构）
LOG_DIR = paths.DATA_DIR / "toolgroup_logs"

#: 只保留最新 N 个明细日志（calls.jsonl 不受限）
LOG_KEEP = 200

#: 单条明细日志写盘上限（超过就只写裁剪版）
LOG_MAX_CHARS = 200_000

#: 明细日志里单个 data 字段超过该长度就落 sidecar（`raw/`），日志占位带 full 路径；
#: 保证结果里的「完整内容见 log」在 data 过大时仍然成立（占位不再是无路可走的死字符串）。
DATA_OMIT_CHARS = 8000

#: token 预算默认值与夹取范围
DEFAULT_BUDGET = 600
MIN_BUDGET = 120
MAX_BUDGET = 4000

#: 单块结果里「关键」/「证据」的条数上限（超出部分会计入"另有 N 条已省略"，不许静默丢弃）。
#: 24 / 8 是历史值：关键行是模型真正要读的东西，证据只用来抽查依据。
_MAX_KEY_LINES = 24
_MAX_EVIDENCE_LINES = 8

#: v0.7 的 20 个 canonical action（原样保留，向后兼容）
_LEGACY_ACTIONS: tuple[str, ...] = (
    "help",
    "deliver",
    "verify",
    "diagnose",
    "reason",
    "think",
    "research",
    "spec",
    "design",
    "vision",
    "computer",
    "recall",
    "context",
    "bigproject",
    "code",
    "calc",
    "decode",
    "learn",
    "capability",
    "bridge",
)

#: 31 个 canonical action = 老 20 个 + kit 的 11 个能力家族
#: 顺序即 schema enum 顺序（也决定 help 分组与路由平局优先级）
ACTIONS: tuple[str, ...] = _LEGACY_ACTIONS + tuple(kit.ACTIONS_EXT)

#: 模型常用词 → canonical action（大小写/空格不敏感）
ALIASES: dict[str, str] = {
    "search": "research",
    "web": "research",
    "rag": "research",
    "knowledge": "research",
    "query": "research",
    "资料": "research",
    "检索": "research",
    "failure": "diagnose",
    "debug": "diagnose",
    "error": "diagnose",
    "报错": "diagnose",
    "排障": "diagnose",
    "run": "deliver",
    "build": "deliver",
    "project": "deliver",
    "项目": "deliver",
    "gate": "verify",
    "check": "verify",
    "test": "verify",
    "验收": "verify",
    "status": "verify",
    "state": "bigproject",
    "resume": "bigproject",
    "impact": "bigproject",
    "scale": "bigproject",
    "rename": "bigproject",
    "intent": "spec",
    "clarify": "spec",
    "plan": "spec",
    "规格": "spec",
    "ui": "design",
    "ux": "design",
    "color": "design",
    "theme": "design",
    "配色": "design",
    "screenshot": "vision",
    "截图": "vision",
    "看图": "vision",
    "pc": "computer",
    "desktop": "computer",
    "本机": "computer",
    "lesson": "recall",
    "experience": "recall",
    "经验": "recall",
    "教训": "recall",
    "ledger": "context",
    "账本": "context",
    "facts": "context",
    "can": "capability",
    "能力": "capability",
    "usage": "help",
    "怎么用": "help",
    "目录": "help",
    "sidecar": "bridge",
    "桥接": "bridge",
    "副脑": "bridge",
    "decision": "reason",
    "decide": "reason",
    "risk": "reason",
    "spec": "spec",
    # 代码（v0.6.0）
    "read": "code",
    "read_code": "code",
    "edit": "code",
    "patch": "code",
    "write_code": "code",
    "grep": "code",
    "codebase": "code",
    "代码": "code",
    "源码": "code",
    "改代码": "code",
    "写代码": "code",
    "解释代码": "code",
    # 计算（v0.6.0）
    "math": "calc",
    "calculate": "calc",
    "计算": "calc",
    "算数": "calc",
    "求和": "calc",
    "sum": "calc",
    # 解包/解码/取证（v0.7.0）
    "decode": "decode",
    "unpack": "decode",
    "unzip": "decode",
    "decompress": "decode",
    "decode64": "decode",
    "forensic": "decode",
    "filetype": "decode",
    "magic": "decode",
    "解包": "decode",
    "拆包": "decode",
    "解码": "decode",
    "解压": "decode",
    "解密": "decode",
    "脱壳": "decode",
    "逆向": "decode",
    "取证": "decode",
    # v1.1：安卓包操作全部落 decode（sub=apk*）
    "apk": "decode",
    "android": "decode",
    "安卓": "decode",
    "manifest": "decode",
    "重打包": "decode",
    "签名": "decode",
    # 经验沉淀（v0.6.0）
    "capture": "learn",
    "distill": "learn",
    "沉淀": "learn",
    "吸取": "learn",
    "存档": "learn",
    "experience_rag": "learn",
}

#: action 文档（help 输出用；一行一条，受预算裁剪）
ACTION_DOC: dict[str, dict[str, str]] = {
    "help": {"args": "query?", "when": "查 action 目录与示例（等价 dah_help）",
             "example": '{"action":"help"}'},
    "deliver": {"args": "task, workspace?, spec_path?, assume?, cleanroom?",
                "when": "一句话交付项目：规格→计划→生成→门禁→报告",
                "example": '{"action":"deliver","task":"做一个命令行待办工具","params":{"assume":true}}'},
    "verify": {"args": "workspace, milestone?, cleanroom?",
               "when": "跑项目门禁/看状态（真实验收，不是口头完成）",
               # 注意：verify 天然需要"先有项目"，无法脱离前置条件独立可执行。示例给一个
               # **真实存在**的交付产物路径作参照（不是占位符——占位符照抄必然失败）。
               "example": '{"action":"verify","params":{"workspace":"data/trash/mod3"}}'},
    "diagnose": {"args": "task|text, workspace?",
                 "when": "报错/日志失败归因（假设排序+最小诊断集+下一个探针）",
                 "example": '{"action":"diagnose","task":"<traceback 文本>"}'},
    "reason": {"args": "mode?, text, options?, criteria?, weights?",
               "when": "多准则决策/规格评审/风险登记（确定性规则引擎）",
               "example": '{"action":"reason","params":{"mode":"decision","options":["A","B"],"criteria":["成本","风险"]}}'},
    "think": {"args": "task|text, mode?, workspace?",
              "when": "把推理步骤逐条展开（大声思考，非 LLM 生发）",
              "example": '{"action":"think","task":"<报错>"}'},
    "research": {"args": "task|question, queries?, local_only?",
                 "when": "事实/资料/最新信息（本地 RAG+联网，带引用与证据缺口）",
                 "example": '{"action":"research","task":"Python 的 GIL 是什么"}'},
    "spec": {"args": "sub(intent|clarify|spec|plan), text?, spec_path?",
             "when": "需求澄清/规格确认书/任务 DAG",
             # 示例里的 text 必须是一段**真实需求**：原来写 "..." 会被判成"需求还不够明确"，
             # 模型照抄永远跑不通（第 62 轮实测）。
             "example": '{"action":"spec","params":{"sub":"spec","text":"做一个命令行待办工具，JSON 存储，支持增删改查"}}'},
    "design": {"args": "query|task, platform?",
               "when": "设计系统：配色/字体/版式/UX 规则",
               "example": '{"action":"design","task":"SaaS 数据看板 深色"}'},
    "vision": {"args": "sub(status|screenshot|review|page), image?, url?",
               "when": "截图与视觉评审（无 VLM 时诚实失败）",
               "notes": "没给 image 时评审的是当前屏幕，结论会点明——别把它当成你那张图的结论",
               # 示例必须本机可执行：`review` 需要一张 sidecar 能读到的截图（路径基准在 sidecar
             # 侧，写仓库相对路径会报 IMAGE_NOT_FOUND）；`screenshot` 自己截一张，零依赖。
             "example": '{"action":"vision","params":{"sub":"screenshot"}}'},
    "computer": {"args": "action(pc 工具名), params?, allow_dangerous?",
                 "when": "本机屏幕/窗口/键鼠（危险动作需显式放行）",
                 "notes": "action 取 pc 工具名：screen_info/window_list/window_focus/screen_screenshot/"
                          "vision_inspect/keyboard_type/keyboard_key/mouse_click/mouse_move/pc_status；"
                          "pc 参数放 params.params{} 里（如 {\"title\":\"记事本\"}、{\"x\":100,\"y\":200}），"
                          "键盘动作前必须先 window_focus 且 verified=true",
                 "example": '{"action":"computer","params":{"action":"screen_info"}}'},
    "recall": {"args": "sub(lesson|experience), query?, task_type?",
               "when": "经验/教训检索与预防检查项",
               "example": '{"action":"recall","params":{"query":"导入错误"}}'},
    "context": {"args": "sub(add|search|pack|stats|build|resume|boost|round), text?, facts?, query?, workspace?, budget_chars?, round_no?",
                "when": "跨会话事实账本 + 上下文重建包（round 把本轮压成可粘贴块；build/resume/boost 补上下文）",
                "example": '{"action":"context","params":{"sub":"round","round_no":7,"facts":["改 A.py:12","pytest 退出码 0，1604 passed"]}}'},
    "bigproject": {"args": "sub(state|resume|impact|scale|rename), workspace?, changed?, old?, new?, apply?",
                   "when": "大项目状态/断点续跑/改动影响面/规模规划/符号改名（默认只预览）",
                   "example": '{"action":"bigproject","params":{"sub":"impact","workspace":"...","changed":["src/app.py"]}}'},
    "code": {"args": "sub(map|read|explain|search|symbols|write|patch|test|trace|refs|run|apply|lint), workspace, path?, paths?, symbol?, query?, text?, diff?, dry_run?, context?, word?, lang?",
             "when": "代码读写/结构解释/检索/符号索引/跑测试（含失败定位与 traceback 溯源）",
             "notes": "test 用 paths 传文件列表（默认 300s；超时会明说「没跑完」，不算通过）；改代码先 search/symbols 定位再 patch/apply",
             # 示例必须**本机可执行**：这条原来指向不存在的 data/projects/demo：
             #   `code` explain 会报 ValueError: not-found: '.'（第 62 轮实测）。
             # 现在指向仓库里真实存在的文件，且用文件里真实存在的符号名。
             "example": '{"action":"code","params":{"sub":"explain","workspace":".","path":"dah/toolgroup.py","symbol":"dispatch"}}'},
    "calc": {"args": "expr|exprs, labels?, prec?",
             "when": "精确计算（Decimal；0.1+0.2=0.3，支持百分号与 sqrt/round 等）",
             "example": '{"action":"calc","params":{"expr":"12% * 300 + 0.1 + 0.2"}}'},
    "decode": {"args": "sub(auto|detect|decode|strings|entropy|xor|hash|archive|bin|pyc|png|pdf|jwt|technique|apk*|elf*), path?, text?, hex?, chain?, name?, out?, changes?, addr?, symbol?, filter?, kind?",
               "when": "解包/解码/编码识别/加壳与二进制取证；APK 清单·条目·替换·重打包·签名·校验；安卓 .so（ELF）段表·符号·VA↔文件偏移换算·函数字节·重定位表(reloc)·dry-run 改字节",
               "notes": "APK 改包四步 apk-replace→apk-repack→apk-sign→apk-verify；ELF 地址换算走 elf-va（别硬编码 va-0x4000）；不破解密码/不绕 DRM",
               "example": '{"action":"decode","params":{"sub":"auto","text":"SGVsbG8sIERBSCE="}}'},
    "learn": {"args": "sub(capture|search|stats|index|govern|prune|maintain), task?, query?, task_type?, workspace?",
              "when": "经验沉淀与自有经验 RAG（沉淀→索引→检索/治理）",
              "example": '{"action":"learn","params":{"sub":"capture","task":"修完导入错误","result":"ok"}}'},
    "capability": {"args": "—", "when": "能力边界：能/不能交付什么",
                   "example": '{"action":"capability"}'},
    "bridge": {"args": "probe?", "when": "本机 sidecar（slm/guard/pc）可用性检查",
               "example": '{"action":"bridge"}'},
}

#: kit 家族文档（注册表生成：名字/子命令/参数/示例都来自各家族 SPEC，避免手写漂移）
ACTION_DOC.update(kit.DOC_EXT)

#: 路由关键词权重（中文子串/英文小写子串；3=强证据，2=中，1=弱）
_KEYWORDS: dict[str, dict[str, int]] = {
    "diagnose": {
        "modulenotfounderror": 3,
        "no module named": 3,
        "filenotfounderror": 3,
        "jsondecodeerror": 3,
        "valueerror": 3,
        "scripterror": 3,
        "oserror": 3,
        "permissionerror": 3,
        "timeouterror": 3,
        "connectionerror": 3,
        "recursionerror": 3,
        "indentationerror": 3,
        "nameerror": 3,
        "assertionerror": 3,
        "traceback": 3, "exception": 3, "报错": 3, "错误": 2, "失败": 2, "崩溃": 3,
        "排查": 3, "bug": 3, "根因": 3, "定位": 2, "keyerror": 3, "attributeerror": 3,
        "typeerror": 2, "importerror": 3, "异常": 2, "修复": 2, "不工作": 2, "failed": 2,
        "为什么报": 3, "堆栈": 2, "日志": 1,
    },
    "deliver": {
        "做一个": 3, "帮我做": 3, "实现一个": 3, "实现": 2, "开发": 2, "交付": 3,
        "做出来": 3, "做出来并": 3, "项目": 2, "程序": 2, "网站": 2, "应用": 2, "app": 1,
        "游戏": 2, "脚手架": 2, "写个": 2, "搭建": 2, "生成一个": 2, "命令行": 1, "系统": 1,
        "工具": 1,
    },
    "verify": {
        "跑下验收": 4,
        "能交付了": 4,
        "验收一下": 4,
        "是否达到验收": 4,
        "验收标准": 2,
        "验收": 3, "门禁": 3, "gate": 3, "跑通": 2, "测试通过": 2, "通过率": 2,
        "检查一下": 1, "verify": 2, "复验": 2, "什么状态": 3, "现在状态": 3,
        "项目状态": 3, "进度如何": 2, "到哪一步": 2,
    },
    "research": {
        "是什么": 3, "什么是": 3, "为什么": 2, "怎么": 1, "如何": 1, "原理": 2,
        "区别": 2, "对比": 2, "最新": 2, "资料": 2, "介绍一下": 2, "解释": 2,
        "查一下": 2, "搜索": 2, "？": 2, "?": 2,
    },
    "design": {
        "配色": 3, "字体": 3, "设计": 3, "ui": 3, "ux": 3, "风格": 2, "主题": 2,
        "色板": 3, "好看": 2, "美化": 3, "视觉": 1,
    },
    "vision": {
        "截图": 3, "看图": 3, "对齐": 2, "布局": 2, "界面截图": 3, "截图检查": 3,
        "截图评审": 3, "视觉": 2,
    },
    "computer": {
        "打开": 2, "点击": 3, "窗口": 2, "键盘": 3, "鼠标": 3, "桌面": 2,
        "拖拽": 3, "双击": 3, "按键": 3, "输入到": 2, "截个屏": 3, "截屏": 3,
        "窗口列表": 3, "当前窗口": 2,
    },
    "recall": {
        "经验": 3, "教训": 3, "复盘": 3, "以前": 2, "修过": 2, "类似": 1, "历史": 1,
    },
    "context": {
        "太长了": 3,
        "压缩一下": 3,
        "压缩关键": 3,
        "关键信息": 2,
        "上下文满": 3,
        "对话太长": 3,
        "上次说": 3,
        "上次说过": 3,
        "之前说过": 3,
        "前面说过": 3,
        "我上次": 2,
        "我记得": 2,
        "之前提到": 3,
        "账本": 3, "记住": 3, "之前说": 3, "上下文": 2, "事实": 2, "决策记录": 2,
    },
    "bigproject": {
        "影响面": 3, "改名": 3, "重构": 2, "规模": 2, "里程碑": 2, "续跑": 3,
        "断点": 3, "rename": 2, "impact": 2, "大项目": 3, "影响哪些": 2,
    },
    "spec": {
        "规格": 3, "需求": 2, "澄清": 3, "计划": 2, "拆解": 2, "确认书": 3,
        "任务拆": 2, "spec": 3,
    },
    "reason": {
        "决策": 3, "选型": 3, "权衡": 3, "风险": 2, "评分": 2, "方案对比": 3,
        "多准则": 3, "评估": 2, "怎么选": 2,
    },
    "capability": {
        "能做什么": 3, "能力边界": 3, "支持什么": 3, "你能": 2, "边界": 2,
    },
    "help": {
        "支持哪些": 3,
        "哪些函数": 3,
        "有哪些函数": 3,
        "参数有哪些": 3,
        "支持什么": 3,
        "有哪些子命令": 3,
        "子命令有哪些": 3,
        "支持哪些操作": 3,
        "帮助": 2, "怎么用": 3, "有哪些工具": 3, "工具组": 3, "help": 3,
    },
    "bridge": {
        "sidecar": 3, "桥接": 3, "副脑": 2, "服务状态": 2,
    },
    "think": {
        "思考过程": 3, "推理过程": 3, "为什么这么": 2, "展开": 1, "分析": 1,
    },
    "code": {
        "跑一下单元测试": 3,
        "执行测试": 3,
        "跑一下这个项目的测试": 3,
        "代码": 2, "源码": 2, "函数": 2, "符号": 2, "调用": 2, "复杂度": 2,
        "解释代码": 3, "这段代码": 3, "读代码": 3, "改代码": 3, "写代码": 2,
        "看代码": 3, "搜索代码": 3, "代码结构": 3, "重构": 3, "跑测试": 3,
        "运行测试": 3, "单元测试": 2, "code": 2, "patch": 3, "grep": 3,
        "哪个文件": 2, "实现位置": 2, "报错在哪": 2,
        ".py": 3, "解释": 1, "文件": 1, "跑一下测试": 3, "看看有没有挂": 3, "测试挂": 3,
        "优化": 2, "性能": 2,
        # v1.1：修 bug 定位 / 查引用（code trace / refs 的强信号）
        "哪一行": 3, "哪行": 3, "定位到": 2, "traceback": 2, "栈帧": 3, "调用栈": 3,
        "谁调用": 3, "被谁调用": 3, "调用方": 3, "定义在哪": 3, "在哪儿定义": 3,
        "哪里定义": 3, "引用": 2, "调用点": 3, "哪个测试挂": 3, "失败原因": 2,
        "测试失败": 2, "报错在哪": 3, "改哪里": 3,
        # v1.2：符号索引 / 检索增强
        "符号索引": 3, "有哪些函数": 3, "所有函数": 3, "哪些类": 3, "列符号": 3,
        "整词": 2, "上下文行": 3, "命中几处": 3, "多少个文件": 2,
    },
    "calc": {
        "是多少": 2,
        "等于几": 3,
        "次方": 3,
        "平方": 3,
        "开方": 3,
        "合计": 3,
        "核一下": 2,
        "加起来": 3,
        "加起来是多少": 3,
        "总共多少": 3,
        "一共多少": 3,
        "是多少钱": 3,
        "相乘": 2,
        "相加": 3,
        "总和": 3,
        "净额": 2,
        "计算": 3, "算一下": 3, "算算": 3, "等于多少": 3, "求和": 3, "加总": 3,
        "百分比": 3, "占比": 2, "预算": 2, "公式": 2, "算术": 3, "乘法": 2,
        "除法": 2, "利息": 2, "折算": 2, "calc": 3, "算错": 2, "核对数字": 3,
    },
    "decode": {
        "密文": 3,
        "这串": 1,
        "是什么内容": 2,
        "编码识别": 3,
        "乱码": 3, "解码": 3, "解包": 3, "拆包": 3, "解压": 3, "解密": 2, "加密": 2,
        "编码": 2, "压缩包": 3, "哈希": 2, "混淆": 2, "壳": 2, "加壳": 3, "二进制": 2,
        "什么壳": 3, "哪种壳": 3, "脱壳": 3, "十六进制": 2, "打不开": 2, "未知格式": 3,
        "文件头": 2, "熵": 2, "还原": 2, "base64": 3, "hex": 2, "zip": 2, "gzip": 2,
        "xor": 2, "md5": 3, "sha256": 3, "sha1": 3, "jwt": 2, "pyc": 3, "摩斯": 2,
        "凯撒": 2, "rots13": 2, "rot13": 2, "转义": 2, "解码器": 3, "解包器": 3,
        # 2026-11-23：「这段转义字符帮我还原成正常文字」实测被 text 抢走（text 有「转义」权重 3，
        # 加上 EXTRA 的「文字」2 得 5；decode 只有「转义」2 + 「还原」2 得 4）。
        # 修法只加**短语级**关键词、不动单词权重：短语更具体，不会把「还原」这类泛词整体
        # 拉向 decode（那会误伤"把图片还原成原尺寸"这种媒体请求）。两条都与现有家族无同词同权冲突。
        "转义字符": 3, "还原成": 4,
        "deobfuscate": 3, "unpack": 3, "decode": 3, "base32": 3, "base85": 3,
        "caesar": 2, "morse": 2, "strings": 1, "取证": 2, "样本": 1,
        "格式未知": 3, "文件格式": 3, "奇怪": 2,
        # v1.1 APK/安卓包（走 dah/apk/，schema 零成本）
        "apk": 3, "安卓": 3, "android": 3, "axml": 3, "二进制xml": 3,
        "manifest": 3, "清单": 2, "重打包": 3, "重新打包": 3, "改包": 3,
        "zipalign": 3, "apksigner": 3, "dex": 3, "smali": 3, "arsc": 3,
        "资源表": 3, "签名": 2, "androidmanifest": 3, "包名": 3,
        # v1.2 安卓 .so（ELF）：改原生库、算地址偏移、查符号
        "elf": 3, "段表": 3, "符号表": 3, "文件偏移": 3, "libil2cpp": 4,
        "so文件": 3, "so 文件": 3, "native库": 3, "native 库": 3,
        "安卓原生库": 3, "原生库": 2, "函数偏移": 3,
        "so里的函数": 4, "so 里的函数": 4, "原生函数": 3, "改so": 4, "改 so": 4,
    },
    "learn": {
        "记一下": 2,
        "记下来": 2,
        "踩的坑": 3,
        "踩坑": 3,
        "坑了": 2,
        "这次教训": 3,
        "记个": 2,
        "存一下经验": 3,
        "沉淀": 3, "吸取": 3, "总结经验": 3, "经验库": 3, "积累经验": 3,
        "记录经验": 3, "学到": 2, "存档": 2, "入库": 2, "反思": 2, "工程的经验": 2,
        "learn": 3, "govern": 2, "经验治理": 3, "经验库里": 3, "搜经验": 3,
        "查经验库": 3,
    },
}

#: kit 家族的家族级关键词（注册表生成；同词同权重不许跨家族重复，见 kit.validate()）
_KEYWORDS.update(kit.KEYWORDS_EXT)

#: 路由补充词（口语/半角空格/常见缩写）：实测 5 条口语用例补这些后全中
#: 说明：放在路由层而不是各家族 SPEC 里，是为了不侵入家族元数据（SPEC 只放"领域词"）。
_KEYWORDS_EXTRA: dict[str, dict[str, int]] = {
    "file": {"文件": 1, "目录": 2, "读出来": 2, "读到": 2},
    "text": {"抽出": 3, "邮箱": 3, "这段文字": 3, "文字": 2},
    "media": {"图片": 2, "尺寸": 2, "分辨率": 2, "缩略": 2},
    "time": {"下周": 3, "哪天": 3, "之后": 2, "月底": 2, "年初": 2, "上个月": 3},
    "net": {"接口": 2, "请求": 2, "响应": 2, "http": 2},
    "doc": {"文档内容": 2, "pdf": 2},
    "sys": {"内存": 2, "磁盘": 2, "占了": 1},
    "flow": {"先写": 2, "再读": 2, "流水线": 3},
    # "继续上次…" 这类接续语要能进 context（否则会被 deliver 的项目词抢走）
    "context": {"继续上次": 3, "上次": 2, "接着上次": 3},
    # "…怎么修的 / 之前修过" 是经验复用信号（否则被 diagnose 的错误词抢走）
    "recall": {"怎么修": 3, "以前修": 2, "踩过": 2},
}
for _extra_action, _extra_words in _KEYWORDS_EXTRA.items():
    _KEYWORDS.setdefault(_extra_action, {}).update(_extra_words)

#: 路由补强词（第 64 轮：43 条标注任务从 74.4% → 100%，38 条留出集从 68.4% → 100%）
#:
#: 为什么单独一块而不是塞回上面：这些词是**按错例诊断**加进去的（缺词/弱信号压强信号/
#: 平局决错），集中放便于日后复查"为什么加这个词"，也不会让主表膨胀难读。
_ROUTE_BOOST: dict[str, dict[str, int]] = {
    # 算术口语（"300 的 18% 是多少"、"核一下…合计"）
    "calc": {"是多少": 2, "等于几": 3, "次方": 3, "平方": 3, "开方": 3, "合计": 3, "核一下": 2},
    # 异常类型必须是 diagnose 的强信号（"ModuleNotFoundError … 怎么修" 曾被 recall 抢走）
    "diagnose": {"modulenotfounderror": 3, "no module named": 3, "filenotfounderror": 3,
                 "jsondecodeerror": 3, "valueerror": 3, "scripterror": 3, "oserror": 3,
                 "permissionerror": 3, "timeouterror": 3, "connectionerror": 3,
                 "recursionerror": 3, "indentationerror": 3, "nameerror": 3,
                 "assertionerror": 3, "闪退": 3, "跑着跑着": 2, "什么原因": 2},
    # 编码/加壳识别
    "decode": {"十六进制": 3, "这串": 2, "是什么内容": 2, "加壳": 3, "编码识别": 3},
    # 日期差与排期（"两个日期之间隔了多久" 曾被 calc 抢走）
    "time": {"日期之间": 4, "隔了多久": 4, "相差多少天": 4, "还有几天": 3,
             "几个工作日": 3, "之间隔": 3, "多久": 2},
    # 下载/网页内容
    "net": {"下载": 3, "链接的": 2, "网页内容": 3, "状态码": 3, "抓取网页": 3},
    # 多步编排的口语（"按顺序把这几个操作一次做完"）
    "flow": {"按顺序": 3, "依次": 3, "一次做完": 3, "一次跑完": 3, "串起来": 3, "连续执行": 3},
    # 文本统计（"统计一下这段话有多少字" 曾被 data 的"统计"抢走）
    "text": {"多少字": 3, "有多少字": 3, "字数统计": 3, "这段话": 2,
             "不一样": 3, "差异": 3, "找不同": 3, "区别在哪": 3, "比对": 3, "两个文件": 2},
    # 经验沉淀（"记一下这次踩的坑" 曾被 code 的"代码"抢走）
    "learn": {"记一下": 2, "记下来": 2, "踩的坑": 3, "踩坑": 3, "这次教训": 3, "存一下经验": 3},
    # 历史细节承接（"我上次说过的那个参数是什么" 曾被 research 的"是什么"抢走）
    "context": {"上次说": 3, "上次说过": 3, "之前说过": 3, "前面说过": 3, "我上次": 2,
                "之前提到": 3, "太长了": 3, "压缩一下": 3, "压缩关键": 3, "对话太长": 3},
    # 跑测试（"帮我跑一下这个项目的测试" 曾被 deliver 的"项目"抢走）
    "code": {"跑测试": 3, "跑一下测试": 3, "执行测试": 3, "跑一下这个项目的测试": 3, "单元测试": 2},
    # 验收（"这个项目能交付了吗，跑下验收" 曾被 deliver 抢走）
    "verify": {"跑下验收": 4, "能交付了": 4, "验收一下": 4, "是否达到验收": 4, "验收标准": 2},
    # 找资料（"帮我找一下关于 asyncio 的官方文档" 落到 help）
    "research": {"官方文档": 3, "找一下关于": 2, "有没有资料": 3},
    # 问工具能力/参数面（"calc 这个工具支持哪些函数" 被 calc 自己抢走）
    "help": {"支持哪些": 3, "哪些函数": 3, "有哪些函数": 3, "参数有哪些": 3, "支持什么": 3,
             "有哪些子命令": 3, "子命令有哪些": 3, "支持哪些操作": 3},
}
for _boost_action, _boost_words in _ROUTE_BOOST.items():
    _KEYWORDS.setdefault(_boost_action, {}).update(_boost_words)

#: 平分时的优先级（越靠前越优先，保证确定性）
_PRIORITY: tuple[str, ...] = (
    "diagnose", "code", "decode", "deliver", "calc", "bigproject", "verify", "research",
    "design", "vision", "computer",
    # v1.0 kit 家族：确定性、零成本优先（文件/文本/数据 → 网络/系统/时间 → 媒体/文档 → 存储/报告）
    # flow 放最前：它只在"流水线/多步/编排"这类明确信号下命中，平局时应让它赢
    # （否则「建个流水线：先写文件再读回来」会被 file 抢走）
    "flow", "file", "text", "data", "net", "sys", "time", "media", "doc", "store", "report",
    "learn", "recall", "context", "spec", "reason", "capability", "think", "bridge", "help",
)

#: 给模型看的服务说明（initialize 时进 instructions；短，不常驻工具 schema）
INSTRUCTIONS = (
    "DAH 工具组：本地确定性内核（非 LLM、零云调用）。只需 2 个工具："
    "dah（主入口：action + task + params，返回单块紧凑结果，token 受 budget_tokens 限制）与 "
    "dah_help（按需查 action 目录）。遇到乱码/未知文件/压缩包/加密/编码/哈希/加壳 → 先 decode；"
    "报错排障 → diagnose；代码读写与解释 → code；精确计算 → calc；交付/验收 → deliver/verify；"
    "查资料 → research；配色字体 → design；经验 → recall/learn；上下文将满 → context；"
    "自造工具沉淀/复用 → bank。"
    "文件/文本/数据/网络/系统/时间/媒体/文档/存储/报告/多步编排/自造工具 → "
    "file/text/data/net/sys/time/media/doc/store/report/flow/bank。"
    "action 省略只传 task 自动路由；结果里的 log 是完整结构文件，需要细节再读。"
)


# ---------------------------------------------------------------------------
# 基础工具：token 估算 / 裁剪 / 日志落盘
# ---------------------------------------------------------------------------
def est_tokens(text: str) -> int:
    """保守估算 token：CJK 按 1 token/字，其余按 3.6 字符/token（与测量口径一致）。"""
    if not text:
        return 0
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    return round(cjk + (len(text) - cjk) / 3.6)


def _clip(text: str, limit: int) -> str:
    """截断到 limit 字符（含省略号）。"""
    text = str(text or "")
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _stamp() -> str:
    """日志文件名用的时间戳（毫秒级，避免同秒覆盖）。"""
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now % 1 * 1000):03d}"


def _log_dir() -> Path:
    return LOG_DIR


def _cleanup_logs(directory: Path, keep: int = LOG_KEEP, pattern: str = "*.json") -> None:
    """只保留最新的 keep 个明细日志（按文件名时间戳排序）。失败静默。"""
    try:
        files = sorted(
            (item for item in directory.glob(pattern) if item.is_file()),
            key=lambda item: item.name,
        )
    except OSError:
        return
    for item in files[:-keep] if len(files) > keep else []:
        try:
            item.unlink()
        except OSError:
            continue


def _raw_file(directory: Path, stem: str, name: str, suffix: str) -> Path:
    """为超大字段挑一个不冲突的 sidecar 路径：`<日志目录>/raw/<stamp>-<name><suffix>`。"""
    raw_dir = directory / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "value"
    target = raw_dir / f"{stem}-{safe}{suffix}"
    index = 1
    while target.exists():
        target = raw_dir / f"{stem}-{safe}-{index}{suffix}"
        index += 1
    return target


def _spill_field(directory: Path, stem: str, key: str, value: Any) -> str:
    """把被占位的 data 字段全量写到 sidecar，返回路径；失败返回空串（退回无路径占位）。"""
    try:
        suffix = ".txt" if isinstance(value, str) else ".json"
        target = _raw_file(directory, stem, key, suffix)
        if isinstance(value, str):
            target.write_text(value, encoding="utf-8")
        else:
            target.write_text(
                json.dumps(value, ensure_ascii=False, default=str, indent=2), encoding="utf-8"
            )
        return str(target)
    except (OSError, TypeError, ValueError):
        return ""


def _reduce_data(data: Any, directory: Path | None = None, stem: str = "") -> Any:
    """把超大 payload 压成可落盘结构。

    单值 > DATA_OMIT_CHARS 时不再只留 `<omitted N chars>` 死占位——那会让结果里的
    「完整内容见 log」变成谎话：模型读 log 只拿到占位，无从还原。现在先把全量写入
    `<日志目录>/raw/` sidecar，占位改成 `<omitted N chars; full content: <路径>>`。
    （2026-12-27 真实事故：zaxiang 会话里 `data.text` 变成 21 字符的占位，与 `chars=32455`
    对不上，模型反复尝试从 log 还原失败，推理陷入自证循环后被用户中断。）
    """
    if not isinstance(data, dict):
        return data
    reduced: dict[str, Any] = {}
    for key, value in data.items():
        try:
            size = len(json.dumps(value, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            size = 0
        name = str(key)
        if size <= DATA_OMIT_CHARS:
            reduced[name] = value
            continue
        full_path = _spill_field(directory, stem, name, value) if directory is not None and stem else ""
        reduced[name] = (
            f"<omitted {size} chars; full content: {full_path}>"
            if full_path
            else f"<omitted {size} chars>"
        )
    return reduced


def _spill_full_record(
    directory: Path, stem: str, action: str, record: dict[str, Any], data: Any
) -> str:
    """整条日志超过 LOG_MAX_CHARS 时把**未裁剪**记录写 sidecar，返回路径；失败返回空串。"""
    try:
        target = directory / "raw" / f"{stem}-{action}.full.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        full = dict(record)
        full["data"] = data
        target.write_text(json.dumps(full, ensure_ascii=False, default=str), encoding="utf-8")
        return str(target)
    except (OSError, TypeError, ValueError):
        return ""


def _write_log(action: str, payload: dict[str, Any], budget: int, latency_ms: int) -> str:
    """写明细日志，返回绝对路径；失败返回空串（不影响调用结果）。"""
    directory = _log_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = _stamp()
        data = payload.get("data")
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "tool": "dah",
            "action": action,
            "ok": bool(payload.get("ok")),
            "latency_ms": latency_ms,
            "budget_tokens": budget,
            "conclusion": payload.get("conclusion", ""),
            "key": payload.get("key", []),
            "evidence": payload.get("evidence", []),
            "next": payload.get("next", ""),
            "data": _reduce_data(data, directory, stamp),
        }
        try:
            blob = json.dumps(record, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            blob = json.dumps({"action": action, "ok": payload.get("ok"), "note": "data 不可序列化"})
        if len(blob) > LOG_MAX_CHARS:
            full_path = _spill_full_record(directory, stamp, action, record, data)
            record["data"] = (
                f"<omitted {len(blob)} chars; full record: {full_path}>"
                if full_path
                else f"<omitted {len(blob)} chars>"
            )
            blob = json.dumps(record, ensure_ascii=False, default=str)
        target = directory / f"{stamp}-{action}.json"
        suffix = 1
        while target.exists():
            target = directory / f"{stamp}-{action}-{suffix}.json"
            suffix += 1
        target.write_text(blob, encoding="utf-8")
        _cleanup_logs(directory, keep=LOG_KEEP)
        _cleanup_logs(directory / "raw", keep=LOG_KEEP * 2, pattern="*")
        return str(target)
    except OSError as exc:  # pragma: no cover - 磁盘异常降级
        print(f"[dah-toolgroup] 日志写入失败: {exc}", file=sys.stderr, flush=True)
        return ""


#: 失败原因归一化：把「随实例变化的部分」替换成占位符，否则每条都是新原因、无法聚类。
_REASON_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Windows 绝对路径（反斜杠），连盘符一起吃掉，否则 C:/D:/E: 会把同类失败切成多条
    (re.compile(r"[A-Za-z]:[\\/][^\s，；、)）」']*"), "<PATH>"),
    # posix 绝对路径（至少两级，避免把 "1/2" 这类分数误伤）
    (re.compile(r"(?<![\w<])/(?:[\w.\-]+/)+[\w.\-]*"), "<PATH>"),
    (re.compile(r"pytest-[\w\-]+"), "<TMP>"),                       # 临时目录
    (re.compile(r"\d{4,}"), "<N>"),                                 # 4 位以上数字（时间戳/id）
    (re.compile(r"0x[0-9a-fA-F]+"), "<HEX>"),
    (re.compile(r"「[^」]{8,}」"), "「<X>」"),                        # 长引用
    (re.compile(r"'[^']{16,}'"), "'<X>'"),
)


#: 失败归类规则（顺序敏感：先具体后笼统）；`re` 字段为正则时按正则匹配。
#:
#: 为什么必须分类（第 22 轮的真实发现）：把磁盘上 593 份 payload 的失败原因聚起来后，
#: 头号原因是「APK 操作需要文件路径（params.path）」25 次——那是 `audit_coverage.py`
#: **故意不带参数**调每个子命令、验证"诚实失败"产生的。同理 `apk-dex-find 需要 params.query`
#: 一堆。也就是说账本上那个 18.7%~30% 的"失败率"把
#:   「按设计拒绝」+「环境缺失」+「诚实地说查不到」+「真 bug」
#: 混成了一个数，于是它既不能当健康指标，也不能当待修清单——我前面几轮差点照着它去
#: "修"根本不是问题的地方。分类之后才有意义：`bug` 才需要修，`missing-param` 是用法信号。
_FAILURE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("env", ("sidecar", "not-found: python", "需要 pillow", "需要 pyyaml", "未安装", "不可用",
             "无法连接", "没有配置", "端点是", "端点不可用")),
    # 「需要 X（params.y）」「需要 params.y」「缺少 y」都是同一种：调用方少给了必填参数
    ("missing-param", ("需要 params", "缺少 ", "需要 task", "需要 workspace", "需要 steps",
                       "需要 action", "需要 query", "需要 path", "需要文件", "需要条目",
                       "需要输出", "需要 out", "需要 value", "需要 key", "需要 name")),
    ("notfound", ("不存在", "找不到", "没找到文件", "not-found")),
    ("evidence", ("没查到可靠依据", "无依据", "没有证据", "查不到", "不做无证据回答", "没有本地依据")),
    ("timeout", ("超时", "timeout", "deadline")),
    ("usage", ("不认识的字符", "不是合法 json", "json 解析失败", "解析失败", "格式不对",
               "不支持的", "不支持 sub", "参数类型", "不是对象", "不是数组", "空消息",
               "摘要解析不到")),
    ("bug", ("内部异常", "traceback", "unexpected", "实现 bug", "assertionerror")),
)


def _classify_failure(conclusion: str) -> str:
    """把失败结论归成可解释的一类；认不出就 `other`。

    口径说明（诚实边界）：这是**基于文案的启发式分类**，不是从调用栈判定。
    它回答"这批失败里有多少像真 bug"，不回答"某个失败到底是不是 bug"——要后者得读 log。
    """
    text = str(conclusion or "").lower()
    if not text.strip():
        return "empty"
    for kind, needles in _FAILURE_RULES:
        if any(needle in text for needle in needles):
            return kind
    return "other"


def _normalize_reason(text: str, limit: int = 60) -> str:
    """把失败结论压成**可聚类的短原因**（路径/数字/长引用换占位符）。

    为什么值得单独做（第 21 轮）：`calls.jsonl` 原来只有 action/ok/延迟/token，
    **没有失败原因**，于是「历史上到底在什么上失败」无从复盘——每次只能看当轮那 200 个
    会轮转的 log。加上归一化原因后，才能问「这周失败最多的是哪类」。
    归一化是必须的：不归一化的话路径和 pytest nodeid 一变就是新原因，聚类等于没做。
    """
    reason = re.sub(r"\s+", " ", str(text or "")).strip()
    for pattern, replacement in _REASON_PATTERNS:
        reason = pattern.sub(replacement, reason)
    return reason[:limit]


def _append_call(
    action: str, ok: bool, latency_ms: int, tokens: int, budget: int, reason: str = ""
) -> None:
    """追加一行调用审计（token 审计脚本 + 失败复盘读它）。失败静默。

    环境变量 `DAH_LEDGER_SOURCE` 非空时会记进 `source` 字段：审计/基准脚本用它打标记
    （`audit` / `bench`），否则复盘时「探针故意不带参数」产生的 `missing-param` 会跟
    真实使用混在一个桶里，把失败率读高好几倍（docs/BENCH.md §25.5 留的开放项）。
    只在设置了才写这个字段，正常调用的行不变胖。
    """
    try:
        directory = _log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        row: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "action": action,
            "ok": bool(ok),
            "latency_ms": int(latency_ms),
            "est_tokens": int(tokens),
            "budget_tokens": int(budget),
        }
        source = os.environ.get("DAH_LEDGER_SOURCE", "").strip()
        if source:
            row["source"] = source[:16]
        # 代码指纹 + pid：外部脚本据此判断「这个进程跑的是不是磁盘上这一版」。
        # 这是唯一**不依赖被测进程自己的代码**的漂移证据（mtime 判定会随进程内旧代码一起失效）。
        try:
            from . import freshness

            row["fp"] = freshness.loaded_fingerprint()
            row["pid"] = os.getpid()
        except Exception:  # noqa: BLE001 - 账本不许因指纹探测而写失败
            pass
        # 只在失败时记原因与归类：成功时多写字段对复盘没价值，却要付每行的存储/读取成本
        if not ok and reason:
            row["reason"] = _normalize_reason(reason)
            row["kind"] = _classify_failure(reason)
        line = json.dumps(row, ensure_ascii=False)
        with (directory / "calls.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:  # pragma: no cover - 审计失败不影响主流程
        return


# ---------------------------------------------------------------------------
# 结果装配：单块文本 + 预算裁剪
# ---------------------------------------------------------------------------
def _payload(
    ok: bool,
    conclusion: str,
    *,
    key: list[str] | None = None,
    evidence: list[str] | None = None,
    next_: str = "",
    data: Any = None,
) -> dict[str, Any]:
    """标准化 action 结果。"""
    return {
        "ok": bool(ok),
        "conclusion": str(conclusion or ""),
        "key": [str(item) for item in (key or []) if str(item).strip()],
        "evidence": [str(item) for item in (evidence or []) if str(item).strip()],
        "next": str(next_ or ""),
        "data": data if data is not None else {},
    }


def _compose(
    action: str,
    payload: dict[str, Any],
    latency_ms: int,
    budget: int,
    log_path: str,
    key: list[str],
    evidence: list[str],
    omitted_key: int,
    omitted_evidence: int,
    conclusion: str,
    next_line: str,
) -> str:
    """拼装单块文本（空段省略；预算裁剪后由调用方传入裁剪结果）。"""
    head = f"DAH[{action}] {'ok' if payload.get('ok') else 'fail'} {latency_ms / 1000:.1f}s budget={budget}"
    lines = [head]
    if conclusion:
        lines.append(f"结论：{conclusion}")
    if key:
        lines.append("关键：")
        lines.extend(f"· {item}" for item in key)
    if omitted_key:
        lines.append(f"  …（另有 {omitted_key} 行关键信息已省略）")
    if evidence:
        lines.append("证据：" + "；".join(evidence))
    if omitted_evidence:
        lines.append(f"  …（另有 {omitted_evidence} 条证据已省略）")
    if next_line:
        lines.append(f"下一步：{next_line}")
    lines.append(f"log：{log_path or '（未落盘）'}")
    return "\n".join(lines)


def _fit_text(
    action: str,
    payload: dict[str, Any],
    latency_ms: int,
    budget: int,
    log_path: str,
) -> str:
    """把结果裁到预算内：先砍证据、再砍关键行、再缩结论/下一步（log 行永保留）。

    **裁剪必须留痕**（2026-11-23 修）：早先 `key[:24]` / `evidence[:8]` 是直接切片的，
    超出的条目**静默消失**，`omitted_key` 只统计"预算不够时 pop 掉的那些"——
    于是 40 条关键行只显示 24 条、却一行提示都没有，模型会以为"看到的就是全部"。
    现在被上限切掉的条数也算进"已省略"，种数由 `_MAX_KEY_LINES` / `_MAX_EVIDENCE_LINES` 决定。
    """
    raw_key = [str(item) for item in (payload.get("key") or [])]
    raw_evidence = [str(item) for item in (payload.get("evidence") or [])]
    conclusion = _clip(payload.get("conclusion", ""), 400)
    key = [_clip(item, 200) for item in raw_key][:_MAX_KEY_LINES]
    evidence = [_clip(item, 220) for item in raw_evidence][:_MAX_EVIDENCE_LINES]
    next_line = _clip(payload.get("next", ""), 300)
    # 被条数上限切掉的，同样要报给模型（这是"静默截断"的来源）
    omitted_key = max(0, len(raw_key) - len(key))
    omitted_evidence = max(0, len(raw_evidence) - len(evidence))
    text = _compose(
        action, payload, latency_ms, budget, log_path, key, evidence,
        omitted_key, omitted_evidence, conclusion, next_line,
    )
    for _ in range(60):
        if est_tokens(text) <= budget:
            return text
        if evidence:
            evidence.pop()
            omitted_evidence += 1
        elif key:
            key.pop()
            omitted_key += 1
        elif len(conclusion) > 40:
            conclusion = _clip(conclusion, max(24, len(conclusion) // 2))
        elif len(next_line) > 30:
            next_line = _clip(next_line, 30)
        else:
            break
        text = _compose(
            action, payload, latency_ms, budget, log_path, key, evidence,
            omitted_key, omitted_evidence, conclusion, next_line,
        )
    if est_tokens(text) > budget:
        # 砍到只剩结论+log 仍超预算：如实说明，不假装合规。
        # 宁可超几个 token，也不让模型把"被压缩过的结论"当成完整结论。
        text += "\n  …（已到预算上限，仍有内容未展示；完整内容见 log，或加大 budget_tokens）"
    return text


def _finish(action: str, payload: dict[str, Any], started: float, budget: int) -> dict[str, Any]:
    """统一收尾：算延迟 → 落盘 → 裁剪文本 → 审计 → 返回单块结果。"""
    latency_ms = int((time.perf_counter() - started) * 1000)
    log_path = _write_log(action, payload, budget, latency_ms)
    text = _fit_text(action, payload, latency_ms, budget, log_path)
    ok = bool(payload.get("ok"))
    # 失败原因优先用「下一步」之前的结论；结论为空时退到第一条关键行/下一步
    reason = ""
    if not ok:
        reason = str(
            payload.get("conclusion")
            or next(iter(payload.get("key") or []), "")
            or payload.get("next")
            or ""
        )
    _append_call(action, ok, latency_ms, est_tokens(text), budget, reason)
    return {"text": text, "is_error": False}


# ---------------------------------------------------------------------------
# 自动路由
# ---------------------------------------------------------------------------
#: 长 base64 / 长 hex 串（用户直接把密文贴进任务里时用来认「解码」意图）
_B64_BLOB = re.compile(r"(?<![A-Za-z0-9+/=])([A-Za-z0-9+/]{16,}={0,2})(?![A-Za-z0-9+/=])")
_HEX_BLOB = re.compile(r"(?<![0-9A-Fa-f])([0-9A-Fa-f]{16,})(?![0-9A-Fa-f])")


def _looks_encoded(text: str) -> int:
    """任务里有「真能解出可读文本」的长 base64 串 / 长 hex 串 → 返回 decode 的信号分。

    必须真解一次再判定：否则 `interoperability` 这类长英文单词会被误判成 base64，
    把正常任务带偏。**用原始大小写判定**（小写化后 base64 解不出原意）。
    """
    import base64
    import binascii

    raw_text = str(text or "")
    for match in _B64_BLOB.finditer(raw_text):
        blob = match.group(1)
        try:
            decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if len(decoded) >= 4:
            printable = sum(1 for char in decoded if char.isprintable() or char in "\n\r\t")
            if printable / len(decoded) >= 0.85:
                return 3
    for match in _HEX_BLOB.finditer(raw_text):
        blob = match.group(1)
        if len(blob) % 2 == 0:
            try:
                if bytes.fromhex(blob):
                    return 2
            except ValueError:
                continue
    return 0


#: 口语填充词（匹配前先剥掉，提高召回；原串仍参与匹配，所以不会降低精度）
_FILLER_RE = re.compile(r"(?:帮我|帮忙|这个|那个|这些|那些|一下|看起来|看看|瞧一瞧|请|给我|能不能|可不可以|可以|的|了|吗|呢|吧|啊)")

#: 空白（"http 请求" 与 "http请求" 视为同一个词）
_WS_RE = re.compile(r"\s+")


def _text_forms(text: str) -> tuple[str, ...]:
    """路由匹配用的多种文本形态：原串 / 去虚词 / 去空白 / 去虚词去空白。

    中文口语里「这个文件的尺寸」「文件尺寸」「文件 尺寸」是同一个意思，但子串匹配只能吃到
    连续原样出现的词。多形态匹配用微秒级 CPU 换掉一大堆"变体关键词"，比逐个补词稳得多
    （v1.0 实测：5 条口语用例从 3 条命中提升到 5 条）。
    """
    base = str(text or "").lower()
    if not base:
        return ("",)
    stripped = _FILLER_RE.sub("", base)
    forms = {base, stripped, _WS_RE.sub("", base), _WS_RE.sub("", stripped)}
    return tuple(form for form in forms if form)


_ASCII_KW = re.compile(r"^[a-z0-9_.\-+#/]+$")


def _kw_hit(word: str, form: str) -> bool:
    """关键词是否命中某文本形态。

    **英文/标识符类关键词必须整词命中**：裸子串会让 `help` 命中 `helper_value`、
    `app` 命中 `apple`、`test` 命中 `latest`——实测「helper_value 在哪里被调用」
    会被路由到 `help` 而不是 `code`。中文关键词没有词边界概念，继续用子串。
    """
    if _ASCII_KW.match(word):
        left = r"(?<![a-z0-9_])" if word[0].isalnum() or word[0] == "_" else ""
        right = r"(?![a-z0-9_])" if word[-1].isalnum() or word[-1] == "_" else ""
        return re.search(left + re.escape(word) + right, form) is not None
    return word in form


def classify(task: str) -> tuple[str, int, list[tuple[str, int]]]:
    """把自然语言任务路由到 canonical action：返回 (action, score, [(action, score)...])。"""
    raw_text = str(task or "")
    forms = _text_forms(raw_text)
    scores: dict[str, int] = {}
    for action, keywords in _KEYWORDS.items():
        score = 0
        for word, weight in keywords.items():
            if word and any(_kw_hit(word, form) for form in forms):
                score += weight
        if score:
            scores[action] = score
    blob_score = _looks_encoded(raw_text)
    if blob_score:
        scores["decode"] = scores.get("decode", 0) + blob_score
    # 任务本身就是一段算式（「12% * 300 + 0.1 + 0.2」「sqrt(2)」）时直接给 calc：
    # 这类输入没有任何中文关键词，否则会落到空路由（第 66 轮实测）。
    if _looks_like_expression(raw_text):
        scores["calc"] = max(scores.get("calc", 0), 6)
    # 排期类说法带数字（「每 15 分钟」「第 3 个周三」），关键词表枚举不出来；
    # 用模式命中给 time 加分，否则这类任务会落到 help/recall 上（第 31 轮实测）。
    schedule_scores = schedule_signal(raw_text)
    if schedule_scores:
        scores["time"] = scores.get("time", 0) + schedule_scores
    if not scores:
        return "", 0, []
    ordered = sorted(
        scores.items(),
        key=lambda item: (-item[1], _PRIORITY.index(item[0]) if item[0] in _PRIORITY else 99),
    )
    best_action, best_score = ordered[0]
    return best_action, best_score, ordered[:3]


def _ambiguous(action: str, score: int, candidates: list[tuple[str, int]]) -> bool:
    """弱证据且与第二名打平 → 视为歧义（强证据 3 分以上直接执行）。"""
    if score <= 0 or len(candidates) < 2:
        return False
    second_action, second_score = candidates[1]
    return second_action != action and second_score == score and score <= 1


# ---------------------------------------------------------------------------
# 各 action 实现：签名统一为 (task, params, budget) -> payload
# ---------------------------------------------------------------------------
#: help 无过滤时的分组视图：7 行覆盖全部 action（比 19 行明细省一半 token，且不漏项）
HELP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("交付/验收", ("deliver", "verify", "spec", "bigproject")),
    ("排障/推理", ("diagnose", "reason", "think")),
    ("资料/设计", ("research", "design")),
    ("代码/计算/解包", ("code", "calc", "decode")),
    ("经验/上下文", ("recall", "learn", "context")),
    ("本机/视觉", ("vision", "computer")),
    ("元信息", ("capability", "bridge", "help")),
) + kit.GROUPS_EXT


def _help_groups() -> list[str]:
    """分组索引行；保证每个 canonical action 都出现（新增 action 自动落到「其他」）。"""

    covered: set[str] = set()
    lines: list[str] = []
    for title, members in HELP_GROUPS:
        present = [name for name in members if name in ACTIONS and name not in covered]
        if not present:
            continue
        covered.update(present)
        lines.append(f"{title}：" + " ".join(present))
    remaining = [name for name in ACTIONS if name not in covered]
    if remaining:
        lines.append("其他：" + " ".join(remaining))
    return lines


#: help 里单次最多列几个子命令明细（带参数面后每行更长，超了就明确报剩余数）
_HELP_SUB_LIMIT = 16

#: 跨家族命中子命令时最多列几行（`path`/`limit` 这类通用参数名会命中很多家族）
_HELP_CROSS_SUB_LIMIT = 8

#: 词级前缀命中至少要有几个子命令才当成「查某个子命令族」（1 个等于精确命中的退化）
_PREFIX_MIN_HITS = 2


def _sub_prefix_hits(text: str) -> list[tuple[str, Any]]:
    """子命令名的**词级**命中：`apk` → apk/apk-list/…，`apk-arsc` → apk-arsc-patch，`dex`/`va` 同理。

    模型记得住「有 APK 解包那一套」，记不住九个裸子命令各叫什么。缺这一层时
    `dah_help query=apk` 只会落到 action 级明细（子命令还被折叠成 `apk*`）——
    等于「知道有这功能，但查不到怎么用」。
    """
    if len(text) < 2:
        return []
    hits: list[tuple[str, Any]] = []
    for name, spec in kit.SPEC_INDEX.items():
        for sub in spec.subs:
            if sub.name == text or sub.name.startswith(f"{text}-") or text in sub.name.split("-"):
                hits.append((name, sub))
    return hits


def _is_param_name(text: str) -> bool:
    """`text` 是不是某个子命令声明的参数名（是的话按参数面处理，别当前缀组）。"""
    return any(
        text in sub.param_names for spec in kit.SPEC_INDEX.values() for sub in spec.subs
    )


def _family_note(action: str) -> str:
    """族级「要点」一句话：先看 ACTION_DOC 手写的，再退回 kit SPEC.notes。

    `Spec.notes` 早就被 7 个家族填上了，但 help 从来没读过它 —— 写了不等于会显示。
    """
    note = str(ACTION_DOC.get(action, {}).get("notes") or "").strip()
    if note:
        return note
    spec = kit.SPEC_INDEX.get(action)
    return str(getattr(spec, "notes", "") or "").strip() if spec is not None else ""


def _note_lines(action: str) -> list[str]:
    """把要点渲染成 key 行（无要点则空列表，绝不占位）。"""
    note = _family_note(action)
    return [f"要点（{action}）：{_clip(note, 220)}"] if note else []


def _kit_sub_match(query: str) -> tuple[list[str], tuple[str, ...]]:
    """help 命中子命令时返回 (明细行, 命中家族元组)。

    按**信号强度**分级，弱信号绝不压过强信号（否则「代码」会命中「…代码块」把真正的
    `code` 挤掉）：
    1. 精确等于家族名          → 该族全部子命令（最强：模型就是在问这个家族）；
    2. 精确等于子命令名/参数名  → 只列命中的子命令（可跨家族）；
    3. 精确等于家族级参数名    → 该族全部子命令；
    4. 只出现在说明文字里      → 返回空，交回 action 级明细（弱信号不当答案）。
    """
    text = str(query or "").strip().lower()
    if not text:
        return [], ()
    specs = kit.SPEC_INDEX
    if text in specs:
        spec = specs[text]
        return [f"{text} 子命令（{len(spec.subs)}）："] + kit.sub_table(text, limit=_HELP_SUB_LIMIT), (text,)

    # 词级前缀组：`apk-arsc` / `elf` / `dex` 这类「查一族」的意图要给出整组，
    # 否则只会命中同名的单个子命令（apk-arsc），把 patch/find 全藏起来。
    prefix_hits = _sub_prefix_hits(text)
    if len(prefix_hits) >= _PREFIX_MIN_HITS and not _is_param_name(text):
        families = {name for name, _sub in prefix_hits}
        if len(families) == 1:
            name = next(iter(families))
            return (
                [f"{name} 子命令（名字含 {text}，命中 {len(prefix_hits)}/{len(specs[name].subs)}）："]
                + kit.sub_rows(name, [sub.name for _family, sub in prefix_hits], limit=_HELP_SUB_LIMIT),
                (name,),
            )
        rows = [f"{family}.{sub.label()}：{sub.when}" for family, sub in prefix_hits[:_HELP_CROSS_SUB_LIMIT]]
        if len(prefix_hits) > len(rows):
            rows.append(f"…另有 {len(prefix_hits) - len(rows)} 个命中（换个更具体的词）")
        return (
            [f"子命令名含 {text}（跨 {len(families)} 个家族，共 {len(prefix_hits)} 个）："] + rows,
            tuple(dict.fromkeys(family for family, _sub in prefix_hits)),
        )

    hits: list[tuple[str, Any]] = [
        (name, sub)
        for name, spec in specs.items()
        for sub in spec.subs
        if sub.name == text or text in sub.param_names
    ]
    if hits:
        families = {name for name, _sub in hits}
        if len(families) == 1:
            name = next(iter(families))
            if len(hits) == len(specs[name].subs):
                return (
                    [f"{name} 子命令（{len(hits)}）："] + kit.sub_table(name, limit=_HELP_SUB_LIMIT),
                    (name,),
                )
            return (
                [f"匹配子命令 → 家族 {name}（命中 {len(hits)} 个）："]
                + kit.sub_rows(name, [sub.name for _family, sub in hits], limit=_HELP_SUB_LIMIT),
                (name,),
            )
        rows = [f"{family}.{sub.label()}：{sub.when}" for family, sub in hits[:_HELP_CROSS_SUB_LIMIT]]
        if len(hits) > len(rows):
            rows.append(f"…另有 {len(hits) - len(rows)} 个子命令命中（换个更具体的词）")
        return (
            [f"命中子命令（跨 {len(families)} 个家族，共 {len(hits)} 个）："] + rows,
            tuple(dict.fromkeys(family for family, _sub in hits)),
        )

    for name, spec in specs.items():
        if text in spec.arg_words:
            return [f"{name} 子命令（{len(spec.subs)}）："] + kit.sub_table(name, limit=_HELP_SUB_LIMIT), (name,)
    return [], ()


def _kit_sub_rows(query: str) -> list[str]:
    """只要明细行（兼容旧调用点）。"""
    return _kit_sub_match(query)[0]


def _help_near_misses(query: str, limit: int = 5) -> list[str]:
    """查询没命中时给近似候选（action 名 + `家族.子命令`），而不是把全部倒出来。

    第 53 轮加：`query='jsno'`（json 的错拼）原来返回全量 31 条 action（2679 字符），
    既不告诉"没命中"也不给候选。用 difflib 在 action 名与子命令名上找相近的。
    """
    import difflib

    text = str(query or "").strip().lower()
    if not text:
        return []
    candidates: list[str] = []
    # 1) action 名（含别名：完整名与去掉动作后缀的短名）
    action_pool = {action.lower(): action for action in ACTIONS}
    # cutoff 0.6：'jsno' vs 'json' 的 SequenceMatcher 比例约 0.75，'decod' vs 'decode' 约 0.83；
    # 0.55 会漏掉短词的换位错拼（第 53 轮实测 jsno 未命中）。
    for name in difflib.get_close_matches(text, list(action_pool), n=limit, cutoff=0.6):
        action = action_pool[name]
        doc = ACTION_DOC.get(action, {})
        candidates.append(f"{action}（{doc.get('args', '')}）— {doc.get('when', '')}")
    # 2) 子命令名：`家族.子命令` 形式，模型可以直接照抄调用
    sub_pool: dict[str, str] = {}
    for family, spec in kit.SPEC_INDEX.items():
        for sub in spec.subs:
            sub_pool[f"{family}.{sub.name}".lower()] = f"{family}.{sub.name}"
    # 2b) 子命令**短名**单独再查一遍：`jsno` 与 `json` 相似度 0.75，但与 `data.json` 只有 0.46
    #     （第 53 轮实测：只查带前缀的全名会漏掉短词错拼）。
    short_pool: dict[str, list[str]] = {}
    for family, spec in kit.SPEC_INDEX.items():
        for sub in spec.subs:
            short_pool.setdefault(sub.name.lower(), []).append(f"{family}.{sub.name}")
    for short_name, labels in short_pool.items():
        if difflib.SequenceMatcher(None, text, short_name).ratio() >= 0.7:
            for label in labels[:2]:
                family, _, sub_name = label.partition(".")
                spec = kit.SPEC_INDEX.get(family)
                item = spec.sub(sub_name) if spec is not None and hasattr(spec, "sub") else None
                params_text = item.params_text() if item is not None else ""
                when = item.when if item is not None else ""
                candidates.append(f"{label}（{params_text}）：{when}")
    for name in difflib.get_close_matches(text, list(sub_pool), n=limit, cutoff=0.6):
        label = sub_pool[name]
        family, _, sub_name = label.partition(".")
        spec = kit.SPEC_INDEX.get(family)
        item = spec.sub(sub_name) if spec is not None and hasattr(spec, "sub") else None
        params_text = item.params_text() if item is not None else ""
        when = item.when if item is not None else ""
        candidates.append(f"{label}（{params_text}）：{when}")
    seen: set[str] = set()
    unique: list[str] = []
    for line in candidates:
        if line not in seen:
            seen.add(line)
            unique.append(line)
    return unique[:limit]


def _act_help(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    query = full._as_text(params.get("query")) or str(task or "")
    # 先算子命令明细：一旦命中具体子命令，它才是答案（action 级行会把预算和重点都挤掉）
    sub_rows, sub_families = _kit_sub_match(query)
    #: 精确命中某个家族时，族级 args 行与子命令明细重复，跳过它省下空间给参数面
    exact_family = query in kit.SPEC_INDEX
    rows: list[str] = []
    matches: list[str] = []
    for action in ACTIONS:
        doc = ACTION_DOC.get(action, {})
        haystack = f"{action} {doc.get('args', '')} {doc.get('when', '')} {doc.get('example', '')}"
        # 也要能查到**口语别名与路由关键词**：模型常用「排障」「报错」「怎么算数」这类说法问，
        # 而它们只存在于 ALIASES/_KEYWORDS 里、不在 args/when 文案中。
        # 第 53 轮实测：漏了这层，`query=排障` 查不到 diagnose（只剩"没命中"）。
        for alias, target in ALIASES.items():
            if target == action:
                haystack += " " + alias
        for word in (_KEYWORDS.get(action) or {}):
            haystack += " " + str(word)
        for word in (_KEYWORDS_EXTRA.get(action) or {}):
            haystack += " " + str(word)
        spec = kit.SPEC_INDEX.get(action)
        if spec is not None:
            haystack += " " + " ".join(
                f"{sub.name} {sub.when} {sub.params_text()}" for sub in spec.subs
            )
        if query and query not in haystack:
            continue
        matches.append(action)
        if exact_family and action == query:
            continue  # 子命令明细已经把参数面全给了，族级这行是重复的
        rows.append(f"{action}（{doc.get('args', '')}）— {doc.get('when', '')}")
    if sub_rows:
        rows = []  # 子命令明细已在手上，别再铺 action 级行（会挤掉参数面）
    conclusion = ""  # 先占位：下面若干分支可能早退或用它判断，避免 UnboundLocalError
    miss_lines: list[str] = []
    if query and not rows and not sub_rows:
        # 无命中时**不许把全部 31 条倒出来**（第 53 轮实测：query='jsno'/'watch' 都会返回
        # 全量 31 行、2679 字符，等于"查不到就全倒给你"——烧预算还不回答问题）。
        # 改为：① difflib 给近似候选（jsno→json、decod→decode）；② 真没有就明说没命中
        # 并只给一行家族名（便宜且能继续查）。
        approximate = _help_near_misses(query)
        if approximate:
            rows = approximate
            conclusion = (
                f"没有精确命中 {query!r}；下面是近似候选（{len(approximate)} 条）"
            )
        else:
            family_line = "全部 " + str(len(kit.SPEC_INDEX)) + " 个家族：" + "/".join(kit.SPEC_INDEX)
            miss_lines = [f"没有命中 {query!r}（action 名/子命令名/参数名/说明里都没有）", family_line]
            conclusion = f"没有命中 {query!r}：换个关键词，或用家族名直接查参数面"
    groups = _help_groups()
    index = groups if not query else []
    # 示例只取强命中家族的：否则 `query=text` 会给出 diagnose 的示例（因为它的 args 里有 text）
    example_actions = list(sub_families) if sub_rows else matches
    examples = [ACTION_DOC[action]["example"] for action in example_actions[:3] if action in ACTION_DOC]
    if not query:
        conclusion = f"DAH 工具组 {len(ACTIONS)} 个 action（分组索引，命中 {len(ACTIONS)}）"
    elif sub_rows:
        conclusion = f"DAH 工具组 {len(ACTIONS)} 个 action（筛={query}，命中 {len(sub_rows) - 1} 行子命令明细）"
    elif miss_lines:
        pass  # 已在上面写好"没有命中"的结论，别覆盖
    elif rows and conclusion.startswith("没有精确命中"):
        conclusion = f"DAH 工具组 {len(ACTIONS)} 个 action（近似匹配 {query!r}，{len(rows)} 条）"
    else:
        conclusion = f"DAH 工具组 {len(ACTIONS)} 个 action（筛={query}，命中 {len(rows)}）"
    # 只在 **stale 时**追加：这是「改了没重载」的唯一可见信号，非 stale 时不该占 help 的 token
    stale_lines: list[str] = []
    try:
        from . import freshness

        if freshness.status().get("stale"):
            stale_lines = freshness.lines()
    except Exception:  # noqa: BLE001 - help 不因探测失败而降级
        stale_lines = []
    note_lines: list[str] = []
    if sub_rows and len(sub_families) == 1:
        note_lines = _note_lines(sub_families[0])
    elif exact_family:
        note_lines = _note_lines(query)
    elif query in ACTIONS:
        # 裸 action 名（code/vision/decode）也要能查到要点：平时它只在 help 里
        note_lines = _note_lines(query)
    return _payload(
        True,
        conclusion,
        key=stale_lines
        + note_lines
        + miss_lines
        + ((sub_rows + rows) if query else (index + ["用 dah_help query=<关键词> 看单个 action 的参数与示例"])),
        evidence=[f"示例：{example}" for example in examples],
        next_=(
            "换成家族名（file/text/data/net/sys/time/doc/media/report/store/flow）查参数面"
            if miss_lines
            else "直接 action=<名字>+params 调用；不确定就只传 task 自动路由；也可 dah_help query=<关键词> 过滤"
        ),
        data={"actions": list(ACTIONS), "matched": matches, "query": query, "groups": groups,
              "stale": bool(stale_lines), "miss": bool(miss_lines)},
    )


def _act_capability(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    result = full.tool_capability({})
    catalog = result.get("capability") or {}
    can = [str(item) for item in (catalog.get("can_deliver") or [])]
    cannot = [str(item) for item in (catalog.get("cannot_deliver") or [])]
    key = []
    # 代码状态放**第一条**：它决定"你看到的其余能力是不是当前这版代码"，被预算裁掉就等于没有
    # （第 30 轮踩坑：这行原来追加在末尾，budget 一紧就被裁；更极端的情况是报告漂移的代码本身
    #  还躺在磁盘上没进进程，于是连一个字都不会出现）。
    try:
        from . import freshness

        key.extend(freshness.lines())
    except Exception:  # noqa: BLE001 - 新鲜度探测失败不该影响能力报告
        pass
    # 家族清单放**第二位**（紧跟代码状态）：可交付/不可交付那两行很长，budget 一紧就会把它们
    # 之后的家族清单裁掉——而"DAH 有哪些家族"恰恰是模型最先要的（第 47 轮实测 budget=300 时
    # 家族名行整个消失，只剩长行）。顺序 = 代码状态 → 家族全量 → 交付边界 → 细节 → 依赖。
    detail_limit = 6 if budget < 900 else (11 if budget >= 1600 else 9)
    family_lines = kit.capability_lines(limit=detail_limit, width=44)
    if family_lines:
        key.append(family_lines[0])  # 「全部 N 个家族：…」这一行必须早出现
    if can:
        key.append("可交付：" + "；".join(_clip(item, 40) for item in can[:4]))
    if cannot:
        key.append("不可交付：" + "；".join(_clip(item, 40) for item in cannot[:4]))
    # v1.0：11 个能力家族 + 本机可选增强依赖（缺依赖 ≠ 不可用，走内置纯 stdlib 实现）
    # limit 跟随预算：预算宽就多展开细节（家族名全量那一行始终在，不受 limit 影响）。
    key.extend(family_lines[1:])
    try:
        from .kit import optdep

        key.extend(optdep.describe())
    except Exception:  # noqa: BLE001 - 能力报告不许因探测失败而崩
        pass
    summary_lines = str(result.get("summary") or "").splitlines()
    return _payload(
        True,
        summary_lines[0] if summary_lines else "能力边界",
        key=key,
        next_="要交付某类项目直接 action=deliver（需求不清会先回澄清问题）",
        data=result,
    )


def _detect_kind(text: str) -> str:
    """从任务文本判断受支持的合成项目类型（crud-cli / data-report）。"""
    lowered = str(text or "").lower()
    report_tokens = ("报表", "统计", "csv", "聚合", "数据分析", "数据报告", "report", "summary")
    return "data-report" if any(token in lowered for token in report_tokens) else "crud-cli"


def _act_deliver(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    # `task` 是 MCP 顶层保留字段，`_merge_params` 不会把顶层 task 并进 params；
    # 模型若按 `{"action":"deliver","params":{"task":"…"}}` 写（params 才是 MCP schema
    # 的正规字段），原来就取不到任务描述 → 报「deliver 需要 task」而用户明明给了
    # （第 60 轮实测）。所以这里补 params 回退，与 diagnose 保持一致。
    text = str(task or full._as_text(params.get("text")) or full._as_text(params.get("task"))
               or full._as_text(params.get("requirement")) or full._as_text(params.get("goal")))
    spec_path_arg = full._as_text(params.get("spec_path"))
    assume = full._as_bool(params.get("assume"), False)
    workspace_arg = full._as_text(params.get("workspace"))
    if not text and not spec_path_arg:
        return _payload(
            False,
            "deliver 需要 task（需求描述）或 params.spec_path",
            key=['最小示例：{"action":"deliver","task":"做一个命令行待办工具，JSON 存储，带增删改查"}'],
            next_="补 task 后重试；需求模糊时我会先回 3 个澄清问题",
        )

    evidence: list[str] = []
    key: list[str] = []
    if spec_path_arg:
        spec_path = Path(spec_path_arg)
        if not spec_path.is_file():
            return _payload(False, f"SPEC 文件不存在: {spec_path}", next_="先 action=spec 生成 SPEC.md 或检查路径")
    else:
        intent_result = full.tool_intent({"text": text})
        intent = intent_result.get("intent") or {}
        if not intent.get("clear") and not assume:
            questions = [str(item) for item in (intent.get("questions") or [])][:3]
            return _payload(
                False,
                "需求还不够明确，先补关键信息（或 params.assume=true 让我按默认假设直接交付）",
                key=[_clip(question, 140) for question in questions],
                evidence=[
                    "缺失维度：" + "、".join(str(item) for item in (intent.get("missing") or [])),
                    f"意图类型：{intent.get('intent_type')}（置信度 {intent.get('confidence')}）",
                ],
                next_='补齐后重试，或 {"action":"deliver","task":"...","params":{"assume":true}}',
                data=intent_result,
            )
        spec_result = full.tool_spec({"text": text})
        spec = spec_result.get("spec") or {}
        project_key = str(spec.get("project_key") or "project")
        if workspace_arg:
            workspace = Path(workspace_arg)
        else:
            # 默认工作区必须**按需求区分**：`project_key` 对中文需求提不出英文词，会统统
            # 落到 `project`，于是第二个不同需求复用同一目录时 guard 报
            # 「契约已冻结 v1，但需求文本发生变化（哈希不同）」——而 deliver 把它包成
            # 「驱动器内部错误: RuntimeError」，模型完全不知道该怎么办（第 62 轮实测：
            # 同一个 example 连跑两次，第二次必失败）。
            # 修法：默认目录名 = project_key + 需求哈希前 8 位。同一需求幂等复用，
            # 不同需求天然分开。
            digest = hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:8]
            workspace = paths.workspace_for(f"{project_key}-{digest}")
        spec_path = Path(workspace) / ".dah" / "SPEC.md"
        markdown = str(spec_result.get("markdown") or "")
        # 蓝图缺失时：用确定性合成蓝图（crud-cli / data-report）补齐，否则 runner 只能 scaffold
        synth_note = ""
        try:
            from .patterns import parse_blueprint

            parsed = parse_blueprint(markdown)
            has_blueprint = bool(parsed.modules)
        except Exception:  # noqa: BLE001 - 解析失败按无蓝图处理
            has_blueprint = False
        if not has_blueprint:
            kind = full._as_text(params.get("kind")) or _detect_kind(text)
            modules = full._as_int(params.get("modules"), 6, minimum=3, maximum=30)
            try:
                from .bigproject.stress import synthetic_spec

                bundle = synthetic_spec(modules, kind)
                markdown = str(bundle["spec_markdown"])
                synth_note = (
                    f"蓝图缺失→用确定性合成蓝图 {kind}×{modules} 模块（模板生成，非 LLM 定制；"
                    f"子命令/字段为通用 CRUD 模板语义，逐字定制需在 SPEC 里给「## 蓝图」JSON；"
                    f"可用 params.kind=crud-cli|data-report、params.modules 调整）"
                )
            except Exception as exc:  # noqa: BLE001 - 合成失败保留原规格（会如实失败）
                synth_note = f"合成蓝图不可用（{type(exc).__name__}: {exc}），按原规格尝试"
        try:
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(markdown, encoding="utf-8")
        except OSError as exc:
            return _payload(False, f"SPEC 写入失败: {exc}", next_="检查 workspace 权限或换路径")
        evidence.append(f"SPEC: {spec_path}")
        if synth_note:
            key.append(_clip(synth_note, 200))
        problems = spec_result.get("problems") or []
        if problems:
            key.append(f"规格校验问题 {len(problems)} 条（已按默认假设补齐）")

    workspace = Path(workspace_arg) if workspace_arg else Path(spec_path).parent.parent
    plan_result = full.tool_plan({"spec_path": str(spec_path), "workspace": str(workspace)})
    plan = plan_result.get("plan") or {}
    tasks = plan.get("tasks") or []
    key.append(f"计划：{len(tasks)} 个任务 / {len(plan.get('layers') or [])} 层")
    run_result = full.tool_run(
        {
            "spec_path": str(spec_path),
            "workspace": str(workspace),
            "cleanroom": full._as_bool(params.get("cleanroom")),
            "max_repairs": full._as_int(params.get("max_repairs"), 2, minimum=0, maximum=10),
        }
    )
    result = run_result.get("result") or {}
    status = str(result.get("status") or "")
    gates = result.get("gates") or []
    gate_text = ", ".join(f"{gate.get('kind')}/{gate.get('status')}" for gate in gates) or "（无）"
    key.insert(0, f"交付：{status}，阶段 {result.get('phase')}，用时 {result.get('duration_ms')}ms")
    key.append(f"门禁：{gate_text}")
    next_actions = [str(item) for item in (result.get("next_actions") or [])]
    report = str(result.get("report") or result.get("report_path") or "")
    evidence.append(f"工作区: {result.get('workspace') or workspace}")
    if report:
        evidence.append(f"报告: {report}")
    payload = _payload(
        status == "success",
        f"项目 {Path(str(result.get('workspace') or workspace)).name} "
        + ("交付成功（门禁已过）" if status == "success" else f"交付未完成（status={status}）"),
        key=key,
        evidence=evidence,
        next_=next_actions[0] if next_actions else ("无" if status == "success" else "看门禁失败项，用 action=diagnose 归因"),
        data=run_result,
    )
    _attach_capture(
        payload,
        task=text,
        workspace=str(result.get("workspace") or workspace),
        success=status == "success",
        task_type="build_project",
    )
    return payload


def _act_verify(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    workspace = full._as_text(params.get("workspace"))
    if not workspace:
        return _payload(
            False,
            "verify 需要 params.workspace（项目工作区路径）",
            next_='先 action=deliver，或传 {"action":"verify","params":{"workspace":"data/projects/xxx"}}',
        )
    status = full.tool_status({"workspace": workspace})
    key = [str(status.get("summary") or "")]
    data: dict[str, Any] = {"status": status}
    ok = bool(status.get("found"))
    plan_file = Path(workspace) / ".dah" / "plan.json"
    do_gate = params.get("milestone") is not None or full._as_bool(params.get("cleanroom")) or plan_file.is_file()
    if do_gate:
        gate_result = full.tool_gate(
            {
                "workspace": workspace,
                "milestone": full._as_int(params.get("milestone"), 1, minimum=1, maximum=99),
                "cleanroom": full._as_bool(params.get("cleanroom")),
            }
        )
        gate = gate_result.get("gate") or {}
        ok = str(gate.get("status")) == "passed"
        key.append(f"门禁 {gate.get('kind')}: {gate.get('status')}")
        # 门禁跑不起来时（如"该工作区还没有项目"），原因在 gate.error/hint，必须提到关键行——
        # 否则正文只剩「门禁 milestone: failed」+ 空 failed_checks，模型无从下手（第 57 轮实测）。
        gate_error = str(gate.get("error") or "").strip()
        gate_hint = str(gate.get("hint") or "").strip()
        # guard 侧真正有用的两句是 reason / next_action（例如 status=blocked 时
        # "项目还没有登记计划（project_plan），里程碑门禁无法确定验收层" + "先调用 project_plan"），
        # 原来一个都没读 → 模型只看到「blocked」却不知道该做什么（第 57 轮实测）。
        gate_reason = str(gate.get("reason") or "").strip()
        gate_next = str(gate.get("next_action") or "").strip()
        gate_extra = str(gate.get("extra_hint") or "").strip()
        if gate_error:
            key.append(f"未能执行：{_clip(gate_error, 170)}")
        if gate_reason:
            key.append(f"未通过原因：{_clip(gate_reason, 170)}")
        if gate_hint:
            key.append(f"修复方向：{_clip(gate_hint, 170)}")
        elif gate_next:
            key.append(f"修复方向：{_clip(gate_next, 170)}")
        elif gate_extra:
            key.append(f"修复方向：{_clip(gate_extra, 170)}")
        for item in (gate.get("failed_checks") or [])[:3]:
            key.append(f"失败项：{_clip(item, 140)}")
        data["gate"] = gate_result
    gate_data = (data.get("gate") or {}).get("gate", {}) or {}
    gate_error = str(gate_data.get("error") or "").strip()
    gate_reason = str(gate_data.get("reason") or "").strip()
    gate_next = str(gate_data.get("next_action") or "").strip() or str(
        gate_data.get("hint") or "").strip() or str(gate_data.get("extra_hint") or "").strip()
    status_found = bool(status.get("found"))
    if ok:
        conclusion = f"工作区 {workspace}：门禁通过"
        next_line = "无"
    elif not status_found and not gate_data:
        # 真的没找到项目（与"门禁没过"是两回事，不能混成一句话骗人）
        conclusion = f"工作区 {workspace}：没找到 DAH 项目状态（先 init/deliver）"
        next_line = "先 action=deliver 建项目；或确认 workspace 是否写错"
    else:
        gate_status = str(gate_data.get("status") or "").strip()
        conclusion = f"工作区 {workspace}：门禁未通过（{gate_status or 'failed'}）"
        if gate_reason:
            conclusion += f"——{_clip(gate_reason, 90)}"
        if gate_next:
            next_line = gate_next
        elif gate_reason:
            next_line = f"先解决：{_clip(gate_reason, 110)}"
        elif gate_error:
            next_line = f"先解决门禁未能执行的原因：{_clip(gate_error, 110)}"
        else:
            next_line = "看失败项修代码后重跑 verify；排障用 action=diagnose"
    payload = _payload(
        ok,
        conclusion,
        key=key[1:],
        evidence=[f"状态: {status.get('summary')}"],
        next_=next_line,
        data=data,
    )
    _attach_capture(payload, task=str(task or workspace), workspace=workspace, success=ok, task_type="verify_project")
    return payload


def _reasoning_key(reasoning: dict[str, Any]) -> list[str]:
    key: list[str] = []
    for item in (reasoning.get("hypotheses") or [])[:3]:
        if isinstance(item, dict):
            claim = _clip(str(item.get("claim") or item.get("hypothesis") or ""), 120)
            posterior = item.get("posterior")
            key.append(f"{claim}（posterior {float(posterior):.2f}）" if isinstance(posterior, (int, float)) else claim)
        else:
            key.append(_clip(str(item), 120))
    minimal = reasoning.get("minimal_diagnoses") or []
    if minimal:
        key.append("最小诊断集：" + "；".join(_clip(str(item), 80) for item in minimal[:2]))
    if reasoning.get("next_probe"):
        key.append(f"下一个探针：{_clip(str(reasoning['next_probe']), 160)}")
    for item in (reasoning.get("findings") or [])[:2]:
        if isinstance(item, dict):
            key.append(f"评审发现：{_clip(str(item.get('message') or item.get('detail') or item), 120)}")
    decision = reasoning.get("decision")
    if isinstance(decision, dict) and decision.get("winner"):
        key.append(f"决策结论：{_clip(str(decision['winner']), 60)}")
    for item in (reasoning.get("risks") or [])[:2]:
        if isinstance(item, dict):
            key.append(f"风险：{_clip(str(item.get('name') or item.get('risk') or item), 80)} RPN={item.get('rpn')}")
    return key


def _act_diagnose(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = str(task or full._as_text(params.get("text")))
    if not text:
        return _payload(
            False,
            "diagnose 需要 task（报错文本/日志）或 params.text",
            next_='把 traceback 或失败输出作为 task 传入；有项目工作区可带 params.workspace',
        )
    result = full.tool_reason(
        {"text": text, "mode": "failure", "workspace": full._as_text(params.get("workspace"))}
    )
    reasoning = result.get("reasoning") or {}
    # 结论行必须是**最可能的根因**，不能是 markdown 标题。
    # 原来取 reasoning.text 的第一行，于是模型看到的是「# 推理报告（模式：failure；结论类别：runtime_error）」，
    # 还要往下读才知道到底为什么错（第 45 轮实测）。
    hypotheses = [item for item in (reasoning.get("hypotheses") or []) if isinstance(item, dict)]
    top = ""
    confidence = float(reasoning.get("confidence") or 0)
    if hypotheses:
        ranked = sorted(hypotheses, key=lambda item: -float(item.get("posterior") or 0))
        top_item = ranked[0]
        # 字段名是 `claim`（不是 text/hypothesis）——写错会静默回退到"没命中任何规则"
        top = str(top_item.get("claim") or top_item.get("text") or "").strip()
        confidence = float(top_item.get("posterior") or confidence)
    if not top:
        for item in (reasoning.get("conclusions") or []):
            if isinstance(item, dict) and str(item.get("text") or "").strip():
                top = str(item["text"]).strip()
                break
    category = str(reasoning.get("category") or "")
    if top:
        conclusion_text = f"{top}（类别 {category or '未分类'}，置信 {confidence:.2f}）"
        next_line = "按下一个探针验证；要展开推理步骤用 action=think"
    else:
        # 没有候选假设：不要内嵌 markdown 标题（「# 推理报告（模式：failure…）」对模型没用），
        # 直接说人话——没识别到已知错误特征，并给出「怎么补」的方向。
        conclusion_text = (
            f"没识别到已知错误特征（类别未分类，置信 {confidence:.2f}）："
            "这段文本里没有可归因的报错行/异常类型"
        )
        next_line = (
            "贴**完整 traceback**（含最后一行 XxxError: ...）或失败输出；"
            "只有正常日志时不必用 diagnose，可直接看 file/text"
        )
    return _payload(
        True,
        _clip(conclusion_text, 220),
        key=_reasoning_key(reasoning),
        evidence=[
            f"engine={reasoning.get('engine')} category={reasoning.get('category')} "
            f"confidence={reasoning.get('confidence')}",
        ],
        next_=next_line,
        data=result,
    )


def _act_reason(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    mode = full._as_text(params.get("mode")) or ("failure" if task and ("error" in task.lower() or "报错" in task) else "auto")
    text = str(task or full._as_text(params.get("text")))
    if not text and not params.get("options") and not params.get("spec"):
        return _payload(
            False,
            "reason 需要 text（待分析内容）或 options（决策候选）",
            next_='示例：{"action":"reason","params":{"mode":"decision","options":["A","B"],"criteria":["成本","风险"]}}',
        )
    result = full.tool_reason(
        {
            "text": text,
            "mode": mode,
            "options": params.get("options"),
            "criteria": params.get("criteria"),
            "weights": params.get("weights"),
            "scores": params.get("scores"),
            "spec": full._as_text(params.get("spec")),
        }
    )
    reasoning = result.get("reasoning") or {}
    summary_lines = str(result.get("summary") or "").strip().splitlines()
    summary_text = summary_lines[0] if summary_lines else "推理完成"
    # 决策模式下"无法判定"不是成功：既没赢家也没有效分数时，必须 ok=false 并说清怎么补，
    # 否则模型会把"决策无法判定"当成"已经给了建议"（第 46 轮：零分数照样报赢家的问题修掉后，
    # 这里也要跟着变成诚实失败）。
    if str(reasoning.get("mode")) == "decision":
        decision = reasoning.get("decision") if isinstance(reasoning.get("decision"), dict) else {}
        winner = str(decision.get("winner") or "")
        heuristic_winner = str(decision.get("heuristic_winner") or "")
        if not winner and not heuristic_winner:
            return _payload(
                False,
                _clip(summary_text, 220),
                key=_reasoning_key(reasoning),
                evidence=[f"engine={reasoning.get('engine')} mode=decision confidence={reasoning.get('confidence')}"],
                next_=(
                    '给每个选项补数值分数：{"mode":"decision","options":'
                    '[{"name":"A","成本":9,"风险":2},{"name":"B","成本":4,"风险":8}],'
                    '"criteria":["成本","风险"],"weights":{"成本":0.7,"风险":0.3}}'
                    '（也可用 params.scores={"A":{"成本":9}} 单独给）'
                ),
                data=result,
            )
        if not winner and heuristic_winner:
            # 有关键词初判：给结论，但**必须标明不是加权裁决**，别让模型当成评分结果。
            return _payload(
                True,
                _clip(f"{heuristic_winner}（关键词初判，非加权评分；补数值分数才能真排序）", 220),
                key=_reasoning_key(reasoning),
                evidence=[f"engine={reasoning.get('engine')} mode=decision confidence={reasoning.get('confidence')}"],
                next_='要确定性裁决：给每个选项补数值分数（options 里直接写 准则名: 数值）',
                data=result,
            )
    return _payload(
        True,
        _clip(summary_text, 220),
        key=_reasoning_key(reasoning),
        evidence=[f"engine={reasoning.get('engine')} mode={reasoning.get('mode')} confidence={reasoning.get('confidence')}"],
        next_="要逐条展开推理用 action=think；要改假设补 params 后重跑",
        data=result,
    )


def _act_think(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = str(task or full._as_text(params.get("text")))
    mode = full._as_text(params.get("mode")) or "auto"
    workspace = full._as_text(params.get("workspace"))
    if not text and not workspace:
        return _payload(
            False,
            "think 需要 task/text 或 params.workspace（读该项目最新归因）",
            next_='示例：{"action":"think","task":"<报错文本>"}',
        )
    result = full.tool_think({"text": text, "mode": mode, "workspace": workspace})
    thoughts = result.get("thoughts") or []
    key = []
    for item in thoughts[:4]:
        if isinstance(item, dict):
            key.append(_clip(f"{item.get('title')}: {item.get('detail')}", 160))
        else:
            key.append(_clip(str(item), 160))
    reasoning = result.get("reasoning") or {}
    # `engine` 在 result 顶层（`reasoning` 里没有这个键）——原来只读 reasoning.engine，
    # 于是证据行永远显示 `engine=None`，模型会以为"推理引擎没跑"（第 56 轮实测）。
    engine = result.get("engine") or reasoning.get("engine") or ""
    confidence = result.get("confidence")
    if confidence is None:
        confidence = reasoning.get("confidence")
    return _payload(
        True,
        f"思考展开 {len(thoughts)} 步（确定性，非 LLM 生发）",
        key=key,
        evidence=[f"confidence={confidence} engine={engine or '（未标注）'}"],
        next_="需要执行验证就用 action=diagnose 的 next_probe",
        data=result,
    )


def _act_research(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    question = str(task or full._as_text(params.get("question")))
    queries = full._as_str_list(params.get("queries"))
    local_only = full._as_bool(params.get("local_only"), False)
    if not question and not queries:
        return _payload(
            False,
            "research 需要 task（问题）或 params.queries（检索词）",
            next_='示例：{"action":"research","task":"Python 的 GIL 是什么"}',
        )
    if queries and not question:
        result = full.tool_research(
            {
                "queries": queries,
                "use_rag": not local_only,
                "budget_chars": full._as_int(params.get("budget_chars"), 4000, minimum=500, maximum=20000),
            }
        )
        research = result.get("research") or {}
        sources = research.get("sources") or []
        key = [str(result.get("summary") or "")[:300]]
        for item in sources[:4]:
            if isinstance(item, dict):
                key.append(f"S{len(key)} {_clip(str(item.get('title') or item.get('url') or ''), 80)} — {item.get('url')}")
        gaps = research.get("gaps") or []
        findings = research.get("findings") or []
        return _payload(
            bool(sources) or bool(findings),
            f"研究完成：{len(sources)} 条来源、{len(findings)} 条事实、{len(gaps)} 个证据缺口",
            key=key[1:],
            evidence=[f"engine={result.get('engine')}"] + [f"缺口：{_clip(str(gap), 80)}" for gap in gaps[:2]],
            next_=(
                "引用来源时按缺口标注未验证；要展开细节读 log"
                if (sources or findings)
                else "没有可用证据：先 action=bridge 看 sidecar，或换 queries 关键词重试；不要凭空下结论"
            ),
            data=result,
        )
    try:
        from .gateway import knowledge

        answer = knowledge.answer(question, use_web=not local_only)
    except Exception as exc:  # noqa: BLE001 - 知识路由不可用时退回通用研究
        result = full.tool_research({"queries": [question], "use_rag": not local_only, "budget_chars": 3000})
        result = dict(result)
        result["fallback_reason"] = f"{type(exc).__name__}: {exc}"
        return _payload(
            bool(result.get("ok", False)),
            "知识路由不可用，已退回通用研究（结果较少）",
            key=[_clip(str(result.get("summary") or ""), 300)],
            next_="检查 slm sidecar（action=bridge）；需要更强的联网检索可用 params.queries",
            data=result,
        )
    content = str(answer.get("content") or "")
    meta = answer.get("meta") or {}
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    citations = [line for line in lines if line.startswith("[S") or line.lstrip().startswith("### [S")]
    kept = int(meta.get("rag_kept") or 0) + int(meta.get("web_kept") or 0)
    has_evidence = bool(citations) or kept > 0
    if has_evidence:
        next_hint = "引用时保留 [S#] 编号；细节见 log"
    else:
        next_hint = (
            "没有可用证据：先 action=bridge 看 slm/pc sidecar 是否可用，或给 params.queries 换 2~4 组关键词重试；"
            "在拿到证据前不要下结论"
        )
    return _payload(
        has_evidence,
        _clip(lines[0] if lines else "未查到可靠依据（本地与联网都没有命中）", 220),
        key=[_clip(line, 160) for line in lines[1:4]],
        evidence=[
            f"本地命中={meta.get('rag_kept')} 联网结果={meta.get('web_kept')} web_used={meta.get('web_used')}",
        ] + citations[:2],
        next_=next_hint,
        data=answer,
    )


def _act_spec(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or "spec").lower()
    text = str(task or full._as_text(params.get("text")))
    answers = params.get("answers")
    if sub == "intent":
        if not text:
            return _payload(False, "spec(intent) 需要 text", next_="传需求原文")
        result = full.tool_intent({"text": text, "context": full._as_text(params.get("context"))})
        intent = result.get("intent") or {}
        return _payload(
            True,
            f"意图门控：clear={intent.get('clear')} confidence={intent.get('confidence')}",
            key=[_clip(str(item), 140) for item in (intent.get("questions") or [])][:3],
            evidence=["缺失维度：" + "、".join(str(item) for item in (intent.get("missing") or []))],
            next_="补答案后用 sub=spec 冻结规格",
            data=result,
        )
    if sub == "clarify":
        if not text:
            return _payload(False, "spec(clarify) 需要 text", next_="传需求原文")
        result = full.tool_clarify({"text": text, "answers": answers, "limit": full._as_int(params.get("limit"), 5, minimum=1, maximum=20)})
        questions = result.get("questions") or []
        return _payload(
            True,
            f"澄清问题 {len(questions)} 条（按 VoI 排序）",
            key=[_clip(str(item.get("question") if isinstance(item, dict) else item), 150) for item in questions[:4]],
            next_='把答案以 ["key=value"] 放 params.answers 再调 sub=spec',
            data=result,
        )
    if sub == "plan":
        spec_path = full._as_text(params.get("spec_path"))
        if not spec_path:
            return _payload(False, "spec(plan) 需要 params.spec_path", next_="先 sub=spec 生成 SPEC.md 并传路径")
        result = full.tool_plan({"spec_path": spec_path, "workspace": full._as_text(params.get("workspace"))})
        plan = result.get("plan") or {}
        tasks = plan.get("tasks") or []
        return _payload(
            True,
            f"计划 {len(tasks)} 个任务 / {len(plan.get('layers') or [])} 层",
            key=[f"任务 {task_item.get('id')}: {_clip(str(task_item.get('title') or task_item.get('name') or ''), 90)}" for task_item in tasks[:5] if isinstance(task_item, dict)],
            evidence=[f"已写入 {result.get('plan_path')}"] if result.get("plan_path") else [],
            next_="要真交付用 action=deliver（会跑门禁）",
            data=result,
        )
    if not text:
        return _payload(False, "spec 需要 text（需求原文）", next_='示例：{"action":"spec","params":{"sub":"spec","text":"做一个命令行待办工具，JSON 存储，支持增删改查"}}')
    out = full._as_text(params.get("out")) or full._as_text(params.get("spec_path"))
    # 冻结前先跑意图门控：需求明确度不足且没给 answers 时**不许冻结**。
    # 第 48 轮实测：「帮我做个系统」这种空话会被冻成一份每句都是同义反复的规格
    # （目标=做个系统 / 成功标准=交付物符合目标描述且可运行 / 范围=完成目标中描述的全部功能），
    # status=frozen、校验问题 0 条 —— 下游 deliver 会照着它交付垃圾还自称符合契约。
    gate = full.tool_intent({"text": text, "context": full._as_text(params.get("context"))})
    intent = gate.get("intent") or {}
    has_answers = bool(answers) if isinstance(answers, (list, tuple, dict)) else False
    if not intent.get("clear") and not has_answers:
        missing = [str(item) for item in (intent.get("missing") or [])]
        questions = [str(item) for item in (intent.get("questions") or [])]
        return _payload(
            False,
            f"需求还不够明确（clear=False，置信 {float(intent.get('confidence') or 0):.2f}），"
            "不冻结规格：先补答案",
            key=[_clip(item, 140) for item in questions[:3]],
            evidence=["缺失维度：" + ("、".join(missing) if missing else "（未识别）")],
            next_=(
                '把答案写进 params.answers（如 ["success=pytest 全绿","io=读 data.csv 输出 JSON"]）'
                "再调 sub=spec；只想知道缺什么就先 sub=intent / sub=clarify"
            ),
            data={"intent": intent, "gate": "blocked"},
        )
    result = full.tool_spec({"text": text, "answers": answers, "out": out})
    spec = result.get("spec") or {}
    return _payload(
        True,
        f"规格 {spec.get('project_key')}：status={spec.get('status')}，校验问题 {len(result.get('problems') or [])} 条",
        key=[_clip(str(item), 140) for item in (result.get("problems") or [])][:3],
        evidence=[f"SPEC: {out}"] if out else ["未落盘（传 params.out 写 SPEC.md）"],
        next_="要交付就 action=deliver（传 params.spec_path 可直接用这份规格）",
        data=result,
    )


def _act_design(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    query = full._as_text(params.get("query")) or str(task or "")
    if not query:
        return _payload(False, "design 需要 task 或 params.query（产品类型/行业/气质）", next_='示例：{"action":"design","task":"SaaS 数据看板 深色"}')
    result = full.tool_design({"query": query, "platform": full._as_text(params.get("platform"), "web") or "web"})
    design = result.get("design") or {}
    style = design.get("style") or {}
    palette = design.get("palette") or {}
    fonts = design.get("fonts") or {}
    layout = design.get("layout") or {}
    key = [
        f"风格：{style.get('name')}",
        f"色板：bg {palette.get('background')} / surface {palette.get('surface')} / text {palette.get('text')} / "
        f"primary {palette.get('primary')} / accent {palette.get('accent')}",
        f"字体：{fonts.get('heading')} + {fonts.get('body')}",
        f"版式：{layout.get('landing_pattern') or layout.get('section_order') or '—'}",
    ]
    # warning 必须出现在**模型能看到的位置**（第 51 轮实测：warning 只躺在 data 里，
    # 正文完全没提，于是"没识别出输入特征、这只是默认风格"被当成确定建议）。
    warning_text = str(result.get("warning") or design.get("warning") or "").strip()
    if warning_text:
        key.insert(0, f"⚠ 注意：{_clip(warning_text, 150)}")
    return _payload(
        bool(result.get("ok", True)),
        f"设计系统：{style.get('name')}（source={design.get('source')}）",
        key=key,
        evidence=[f"css_vars {len(str(result.get('css_vars') or ''))} chars（完整令牌见 log）"],
        next_="落地后可用 action=vision 做视觉验收",
        data=result,
    )


def _act_vision(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or full._as_text(params.get("action")) or "status").lower()
    result = full.tool_visual(
        {
            "action": sub,
            "image": full._as_text(params.get("image")),
            "url": full._as_text(params.get("url")),
            "question": full._as_text(params.get("question")) or str(task or ""),
            "out": full._as_text(params.get("out")),
        }
    )
    ok = bool(result.get("ok"))
    detail = result.get("result") or {}
    # `tool_visual` 的返回**没有顶层 ok**（它把状态放在 result.ok 里，summary 是文案）。
    # 早先这里直接读 result["ok"] → 永远 None → **vision 永远报失败**，而结论却是
    # 「视觉检查成功」（summary 是从内层读的）——语义自相矛盾，模型会当成失败处理。
    if "ok" not in result and isinstance(detail, dict):
        ok = bool(detail.get("ok"))
    key = []
    for item in (detail.get("issues") or detail.get("findings") or [])[:3]:
        key.append(_clip(str(item.get("message") if isinstance(item, dict) else item), 140))
    if detail.get("path"):
        key.append(f"截图：{detail.get('path')}")
    if not ok:
        # 失败时结论必须给**真实原因**，不能用「视觉检查成功」这种文案（否则 ok 与结论打架）
        reason = str(
            detail.get("error") or detail.get("hint") or result.get("hint")
            or result.get("summary") or "视觉检查失败"
        )
        conclusion = _clip(f"视觉检查没做成：{reason}", 200)
        return _payload(
            False,
            conclusion,
            key=key,
            evidence=[f"engine={result.get('engine')} action={sub}"],
            next_="先 action=bridge 确认 pc sidecar 与本地多模态端点；或换 params.image",
            data=result,
        )
    return _payload(
        True,
        _clip(str(result.get("summary") or "视觉检查完成"), 200),
        key=key,
        evidence=[f"engine={result.get('engine')} action={sub}"],
        next_="",
        data=result,
    )


def _act_computer(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    pc_action = full._as_text(params.get("action")) or full._as_text(params.get("pc_action")) or "screen_info"
    pc_params = params.get("params") if isinstance(params.get("params"), dict) else {}
    merged = dict(pc_params)
    if full._as_bool(params.get("allow_dangerous")):
        merged["allow_dangerous"] = True
    result = full.tool_computer({"action": pc_action, "params": merged})
    is_error = bool(result.get("is_error"))
    key = []
    detail = result.get("result") or {}
    for name in ("hwnd", "verified", "title", "path"):
        if detail.get(name) not in (None, "", False):
            key.append(f"{name}={detail.get(name)}")
    return _payload(
        not is_error,
        _clip(str(result.get("summary") or f"pc[{pc_action}]"), 200),
        key=key,
        evidence=[f"engine={result.get('engine')} action={pc_action}"],
        next_=("无" if not is_error else "action=bridge 检查 pc sidecar；危险动作需 params.allow_dangerous=true"),
        data=result,
    )


def _act_recall(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or "lesson").lower()
    query = full._as_text(params.get("query")) or str(task or "")
    limit = full._as_int(params.get("limit"), 10, minimum=1, maximum=100)
    task_type = full._as_text(params.get("task_type"))
    if sub == "experience":
        result = full.tool_experience({"action": "list" if not query else "search", "query": query, "task_type": task_type, "limit": limit})
        # 键名必须按 tool_experience 的真实返回取：list → `trajectories`，search → `entries`。
        # 第 39 轮修的 bug：原来只读 `rows`/`experiences`，两个都不是真实键，
        # 于是**库里 950 条经验、`recall experience` 永远回「0 条」**——模型据此判定"没经验可复用"，
        # 自进化链路就断在这（明明有，却报无）。
        rows = (
            result.get("entries")
            or result.get("trajectories")
            or result.get("rows")
            or result.get("experiences")
            or []
        )
        # list 走 trajectories（轨迹：goal/task_type），search 走 entries（经验：strategy）——
        # 两者不是同一种东西，标注必须区分，否则"经验 N 条"里装的其实是轨迹。
        is_trajectory = bool(result.get("trajectories")) and not result.get("entries")
        noun = "轨迹" if is_trajectory else "经验"
        key = []
        for item in rows[:4]:
            payload = item if isinstance(item, dict) else {"strategy": str(item)}
            summary = (
                payload.get("strategy")
                or payload.get("goal")
                or payload.get("title")
                or payload.get("summary")
                or payload.get("failure_prevention")
                or ""
            )
            kind_tag = payload.get("level") or payload.get("task_type") or ""
            key.append(_clip(f"{kind_tag}：{summary}" if kind_tag else f"{summary}", 140))
        next_line = ("要检索「经验」（带 strategy/failure_prevention）请传 params.query；"
                     "本结果是不带 query 的最近轨迹") if is_trajectory else \
                    "按经验里的条件判断是否适用；不要照抄不匹配的经验"
        return _payload(
            True, f"{noun} {len(rows)} 条（query={query or '全部'}）", key=key,
            evidence=[f"来源 {result.get('db') or 'data/experience.db'}"],
            next_=next_line,
            data=result,
        )
    if full._as_bool(params.get("probe")):
        workspace = full._as_text(params.get("workspace"))
        if not workspace:
            return _payload(False, "recall(probe) 需要 params.workspace", next_="传项目工作区路径")
        result = full.tool_lesson({"action": "probe", "workspace": workspace, "task_type": task_type or "build_project", "limit": limit})
        return _payload(True, _clip(str(result.get("summary") or ""), 200), key=[], next_="命中项要逐条确认再修", data=result)
    result = full.tool_lesson({"action": "list" if not query else "search", "query": query, "task_type": task_type, "limit": limit})
    rows = result.get("lessons") or []
    key = []
    for item in rows[:4]:
        payload = item if isinstance(item, dict) else {}
        signature = payload.get("signature") or payload.get("error_class") or ""
        fix = payload.get("fix") or ""
        key.append(_clip(f"{signature} → {fix}", 160))
    # 0 命中**不是死路**：教训库（lessons.db）与经验 RAG（experag.db）是两个库，
    # 教训库里没有不代表经验库里没有。旧实现只说"0 条"，模型据此判定"没经验可复用"，
    # 而 `learn search` 往往能命中（第 39 轮实测：capture 的经验 recall 为 0、learn 能搜到）。
    next_line = (
        f'教训库里没命中；经验 RAG 里可能还有——用 {{"action":"learn","sub":"search","query":"{_clip(query, 40)}"}} 再查'
        if query and not rows else
        "把命中的预防规则当检查项（params.probe=true 可自动检查）"
    )
    return _payload(
        True, f"教训 {len(rows)} 条（query={query or '全部'}）", key=key,
        evidence=["库：data/lessons.db"],
        next_=next_line,
        data=result,
    )


def _pack_lines(result: dict[str, Any], budget: int, field: str = "text") -> list[str]:
    """把压缩块摊成关键行：按预算裁剪，保留桶顺序，截断要说明。"""
    text = str(result.get(field) or "")
    raw = [line.strip() for line in text.splitlines() if line.strip()]
    if not raw:
        return []
    shown: list[str] = []
    for line in raw:
        candidate = "\n".join(shown + [line])
        if shown and est_tokens(candidate) > budget * 0.75:
            shown.append(f"…（压缩块共 {len(raw)} 行，完整见 log）")
            return shown
        shown.append(_clip(line, 200))
    return shown


def _act_context(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or "stats").lower()
    if sub in ("build", "resume", "boost", "round"):
        try:
            from . import ctxbuild
        except ImportError as exc:
            return _payload(False, f"上下文重建不可用（{exc}）", next_="检查 dah/ctxbuild.py；跨轮事实仍可用 sub=add/search/pack")

        workspace = full._as_text(params.get("workspace"))
        budget_chars = full._as_int(params.get("budget_chars"), 1200, minimum=200, maximum=8000)
        text = str(task or full._as_text(params.get("task")) or full._as_text(params.get("query")) or full._as_text(params.get("text")))
        if sub == "build":
            result = ctxbuild.build(task=text, workspace=workspace, budget_chars=budget_chars)
        elif sub == "resume":
            if not workspace:
                return _payload(
                    False,
                    "context(resume) 需要 params.workspace（项目工作区）",
                    next_='示例：{"sub":"resume","workspace":"data/projects/xxx"}',
                )
            result = ctxbuild.resume(workspace, budget_chars=budget_chars)
        elif sub == "round":
            facts_in = params.get("facts")
            if facts_in in (None, "", [], {}):
                facts_in = str(
                    task
                    or full._as_text(params.get("text"))
                    or full._as_text(params.get("query"))
                    or ""
                )
            if facts_in in (None, "", [], {}):
                return _payload(
                    False,
                    "context(round) 需要 params.facts（本轮事实：改了哪些文件、命令与退出码、决策、坑）",
                    next_='示例：{"sub":"round","round_no":7,"facts":["改 dah/apk/elf.py 新增 1099 行","pytest tests -q 退出码 0，1642 passed","坑：DEX 四个列表各自从 0 累加"]}',
                )
            result = ctxbuild.round_pack(
                facts_in,
                workspace=workspace or "",
                round_no=params.get("round_no"),
                budget_chars=budget_chars,
            )
            if not result.get("ok"):
                return _payload(
                    False,
                    str(result.get("error") or "压缩本轮上下文失败"),
                    next_="检查 params.facts 是否是字符串数组或 {text/kind} 对象数组",
                )
            buckets = result.get("buckets") or {}
            detail = "、".join(f"{name}{count}" for name, count in buckets.items() if count)
            return _payload(
                True,
                f"本轮压缩块 {result.get('chars')} 字符 / {result.get('est_tokens')} tokens"
                + (f"（{detail}）" if detail else "")
                + (f"，裁掉 {result.get('dropped')} 行" if result.get("dropped") else ""),
                key=_pack_lines(result, budget, field="pack"),
                evidence=[f"workspace={workspace or '（未指定，路径保持绝对）'}"],
                next_="这组行就是本轮摘要：下一轮开头直接带上它，别再把原始材料贴回来",
                data=result,
            )
        else:
            if not text:
                return _payload(False, "context(boost) 需要 task 或 params.query", next_='示例：{"sub":"boost","query":"导入报错"}')
            result = ctxbuild.boost(
                text,
                workspace=workspace,
                limit=full._as_int(params.get("limit"), 3, minimum=1, maximum=10),
                budget_chars=min(budget_chars, 600),
            )
        pack = str(result.get("pack") or "")
        lines = [line for line in pack.splitlines() if line.strip()] or list(result.get("lines") or [])
        dropped = result.get("dropped") or []
        chars = len(pack) if pack else sum(len(str(line)) + 1 for line in lines)
        # 丢弃必须**点名**：「丢弃 3 段」不告诉你是哪几段，模型不知道缺什么；
        # 而且 0 行包若无解释，看起来像"成功但没内容"（第 41 轮实测 resume 就是这种）。
        dropped_names = [str(item) for item in (result.get("dropped") or []) if str(item).strip()]
        dropped_text = f"，丢弃 {len(dropped_names)} 段（{'、'.join(dropped_names[:6])}）" if dropped_names else ""
        if not lines:
            hint = (
                "该工作区没有可恢复的上下文段（"
                + ("、".join(dropped_names[:6]) or "state/changed/lessons 都为空")
                + "）：resume 需要 .dah/state.json（bigproject 项目）或近期改动；"
                "只想恢复跨轮事实用 sub=pack，或先 sub=add 写入事实"
            )
        else:
            hint = "需要更长上下文就加大 budget_tokens 与 params.budget_chars；完整包在 log"
        return _payload(
            bool(result.get("ok", True)),
            f"上下文包 {len(lines)} 行 / {chars} 字符（budget={budget_chars}）" + dropped_text,
            key=[_clip(str(line), 200) for line in lines[:20]],
            evidence=[f"来源：{result.get('sources')}"] if result.get("sources") else [],
            next_=hint,
            data=result,
        )
    if sub not in ("add", "search", "pack", "stats"):
        return _payload(False, f"context 不支持 sub={sub}", next_="sub 取 add/search/pack/stats/build/resume/boost", data={})
    args: dict[str, Any] = {
        "action": sub,
        "text": str(task or full._as_text(params.get("text"))),
        "query": full._as_text(params.get("query")),
        "queries": full._as_str_list(params.get("queries")),
        "workspace": full._as_text(params.get("workspace")),
        "budget_chars": full._as_int(params.get("budget_chars"), 4000, minimum=500, maximum=20000),
        "limit": full._as_int(params.get("limit"), 8, minimum=1, maximum=50),
    }
    if params.get("facts") is not None:
        args["facts"] = params.get("facts")
    result = full.tool_context(args)
    summary = _clip(str(result.get("summary") or f"context({sub})"), 200)
    key: list[str] = []
    next_ = "关键参数/决策要跨轮保真就 sub=add；上下文将满用 sub=pack"
    if sub == "pack":
        key = _pack_lines(result, budget)
        next_ = "这组行就是本轮摘要：原样留存即可；下一轮开头用 sub=resume 一次恢复，别再翻旧材料"
    elif sub == "search":
        for hit in (result.get("hits") or [])[:8]:
            text = str(hit.get("text") or hit.get("value") or "").strip()
            if text:
                key.append(f"[{hit.get('kind') or 'fact'}] {text}")
        next_ = "命中不合意就换 query 再搜；要一次拿全部相关上下文用 sub=pack"
    else:
        stats = result.get("stats") or {}
        if isinstance(stats, dict):
            key = [f"{name}={value}" for name, value in list(stats.items())[:6]]
    return _payload(
        True,
        summary,
        key=key,
        evidence=[f"workspace={args['workspace'] or '（全局 data/context.db）'}"],
        next_=next_,
        data=result,
    )


def _act_bigproject(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or "state").lower()
    workspace = full._as_text(params.get("workspace"))
    if sub in ("state", "resume", "impact") and not workspace:
        return _payload(False, f"bigproject({sub}) 需要 params.workspace", next_='示例：{"action":"bigproject","params":{"sub":"state","workspace":"data/projects/xxx"}}')
    if sub == "state":
        result = full.tool_bigproject_state({"workspace": workspace})
    elif sub == "resume":
        result = full.tool_bigproject_resume({"workspace": workspace})
    elif sub == "impact":
        changed = params.get("changed")
        if not changed:
            return _payload(False, "bigproject(impact) 需要 params.changed（改动文件列表）", next_='示例：{"changed":["src/app.py"]}')
        result = full.tool_bigproject_impact({"workspace": workspace, "changed": changed})
    elif sub == "scale":
        result = full.tool_bigproject_scale(
            {
                "spec_path": full._as_text(params.get("spec_path")),
                "modules": full._as_int(params.get("modules"), 8, minimum=1, maximum=50),
                "kind": full._as_text(params.get("kind"), "crud-cli") or "crud-cli",
            }
        )
    elif sub == "rename":
        old = full._as_text(params.get("old"))
        new = full._as_text(params.get("new"))
        if not old or not new:
            return _payload(False, "bigproject(rename) 需要 params.old 与 params.new", next_='先 dry-run：{"sub":"rename","old":"a","new":"b"}；确认后 apply=true 才落盘')
        if not workspace:
            return _payload(False, "bigproject(rename) 需要 params.workspace", next_='示例：{"sub":"rename","workspace":"data/projects/xxx","old":"a","new":"b"}')
        result = full.tool_bigproject_rename(
            {"workspace": workspace, "old": old, "new": new, "apply": full._as_bool(params.get("apply"), False)}
        )
    else:
        return _payload(False, f"bigproject 不支持 sub={sub}", next_="sub 取 state/resume/impact/scale/rename", data={})
    key = []
    for name in ("phase", "status", "next_action"):
        value = (result.get("state") or {}).get(name) if isinstance(result.get("state"), dict) else None
        if value:
            key.append(f"{name}={value}")
    # 失败原因必须出现在正文：`rename_symbol` 把真实原因放在 rename.error 里
    # （例如「歧义拒做：旧符号还从其它模块被导入（疑似 re-export）」），
    # 原来只显示「0 个文件 / 0 处；ok=False」，模型会以为工具坏了或符号不存在（第 52 轮实测）。
    failure_reason = ""
    if isinstance(result, dict):
        failure_reason = str(result.get("error") or "").strip()
        if not failure_reason and isinstance(result.get("rename"), dict):
            failure_reason = str(result["rename"].get("error") or "").strip()
    if sub == "rename":
        applied = bool(params.get("apply"))
        changed = list(result.get("changed_files") or [])
        if applied:
            if changed:
                key.append(f"已落盘 {len(changed)} 个文件")
            else:
                key.append("未落盘（没有可改写的文件）")
        else:
            key.append("这是 dry-run 预览（未改文件）；params.apply=true 才落盘")
    if failure_reason:
        key.insert(0, f"失败原因：{_clip(failure_reason, 170)}")
    # next_ 按 sub 与结果动态给：原来所有 sub 都回同一句「改名前先 dry-run」，
    # 连 state/impact/scale 都回它，等于没给建议（第 52 轮实测）。
    next_map = {
        "state": "契约/计划未完成时用 action=spec（sub=spec/plan）；已就绪用 action=deliver",
        "resume": "按 next_action 继续；里程碑门禁用 action=verify",
        "impact": "改完文件后跑测试：action=code（sub=test）或 sys exec pytest",
        "scale": 'kind 取 crud-cli / data-report；要冻结契约先 action=spec（sub=spec）',
        "rename": "改名前先 dry-run 看 journal；确认后 apply=true",
    }
    if sub == "rename" and failure_reason:
        next_line = (
            "先消除歧义（处理 re-export / 统一导入路径）再重试；"
            "或改用更具体的限定名；确认无歧义后 apply=true 落盘"
        )
    elif failure_reason:
        next_line = f"按失败原因修正参数或工作区后重试：{_clip(failure_reason, 120)}"
    else:
        next_line = next_map.get(sub, "sub 取 state/resume/impact/scale/rename")
    # ok 判定：`_fail()` 只设 is_error/error，不设 ok，于是原来 `bool(result.get("ok", True))`
    # 把失败当成功（`scale` 参数非法时正文写"失败"却 ok=true，第 52 轮实测）。
    if "ok" in result:
        result_ok = bool(result.get("ok"))
    elif "is_error" in result:
        result_ok = not bool(result.get("is_error"))
    else:
        result_ok = True
    return _payload(
        result_ok,
        _clip(str(result.get("summary") or f"bigproject({sub})"), 200),
        key=key,
        next_=next_line,
        data=result,
    )


def _act_bridge(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    result = full.tool_bridge_status({"probe": full._as_bool(params.get("probe"))})
    # `tool_bridge_status` 返回的键是 **bridge**（不是 servers/entries）。
    # 第 50 轮实测：只读 servers/entries 时列表恒空，结构化状态全靠 summary 被截到 200 字
    # 才"碰巧"露出来——一旦截断，后面的 sidecar 就静默消失。三个键都认。
    servers = result.get("bridge") or result.get("servers") or result.get("entries") or []
    key = []
    for item in servers[:6]:
        if isinstance(item, dict):
            name = item.get("server") or item.get("name")
            available = item.get("available")
            count = item.get("tools") or item.get("tool_count")
            # 措辞与 `tool_bridge_status` 的 summary 保持一致：可用 / 缺失（不再混用"不可用"）
            state = "可用" if available else "缺失"
            if item.get("running") is False and available:
                state += "（未拉起验证）"
            key.append(f"{name}: {state}" + (f"（{count} 工具）" if count else ""))
    if not key:
        key.append("没有可用的 sidecar 状态条目（bridge 层未返回列表）")
    return _payload(
        True,
        _clip(str(result.get("summary") or "sidecar 状态"), 200),
        key=key,
        next_="不可用时按提示装/启动 sidecar；research/vision/computer 依赖它们",
        data=result,
    )


# ---------------------------------------------------------------------------
# v0.6.0 新能力：代码 / 计算 / 经验沉淀（各自模块局部导入，缺失时只降级该 action）
# ---------------------------------------------------------------------------
#: 从任务文本里捞路径（绝对盘符路径 或 含扩展名的相对路径）
_PATH_IN_TEXT = re.compile(
    r"[A-Za-z]:[\\/][^\s\"'，。；、）]+"
    r"|[A-Za-z0-9_.\-]+(?:[\\/][A-Za-z0-9_.\-]+)*\.[A-Za-z0-9]{1,8}"
)


def _infer_target(task: str) -> tuple[Path | None, str]:
    """从任务文本推断 (工作区根, 相对路径)；推断不出返回 (None, "")。

    只在明显是文件/目录路径时命中；多候选无法唯一确定就不猜（保持诚实）。
    """
    text = str(task or "")
    if not text:
        return None, ""
    for match in _PATH_IN_TEXT.finditer(text):
        raw = match.group(0).strip("。，；、:：()（）[]【】<>\"'`")
        if not raw:
            continue
        candidate = Path(raw)
        trials: list[Path] = []
        if candidate.is_absolute():
            trials.append(candidate)
        else:
            trials.append(Path.cwd() / candidate)
            projects = paths.PROJECTS_DIR
            if projects.is_dir():
                try:
                    for project in sorted(projects.iterdir()):
                        if not project.is_dir():
                            continue
                        trials.append(project / candidate)
                        trials.append(project / candidate.name)
                        parts = candidate.parts
                        if len(parts) > 1:
                            trials.append(project.joinpath(*parts[1:]))
                except OSError:
                    pass
        for trial in trials:
            try:
                if trial.is_file():
                    return trial.parent, trial.name
                if trial.is_dir():
                    return trial, ""
            except OSError:
                continue
    return None, ""


def _code_fail_reason(result: dict[str, Any]) -> str:
    """code 子命令失败原因：error → note → errors[] 第一条 → 「未知原因」。

    单独抽出来是因为**结论行与关键行必须一致**：曾经关键行只看 error/note，
    而 apply 的原因在 errors[] 里，于是同一份结果出现
    「结论：…: not-found」+「失败：未知原因」两个互相矛盾的说明（第 40 轮实测）。
    """
    candidate = result.get("error") or result.get("note")
    if candidate:
        return str(candidate)
    for item in result.get("errors") or []:
        text = str(item or "").strip()
        if text:
            return text
    return "未知原因"


def _code_fail_next(sub: str, result: dict[str, Any], root: Path) -> str:
    """按**这次失败的具体原因**给下一步（通用套话等于没指导，见第 40 轮实测）。"""
    reason = str(_code_fail_reason(result)).lower()
    if sub == "apply":
        if "not-found" in reason:
            return (
                f"diff 头里的路径是**相对工作区根**解析的，当前根是 {root}；"
                "把 params.workspace 指到这些路径的上一层目录（如仓库根）再试，"
                "或先用 sub=map 确认相对路径拼出来是什么"
            )
        if "absolute-path" in reason:
            return (
                "diff 头里不能用绝对路径（安全策略）；改成相对 params.workspace 的路径，"
                f"例如把前缀换成相对 {root} 的形式"
            )
        if "hunk" in reason or "上下文" in reason:
            return "上下文对不上：先用 sub=read 读目标行确认现状，再重新生成 diff；可加大 allow_offset"
        return "先用 dry_run=true 只看对齐结果；确认路径与上下文都对了再落盘"
    if sub == "write":
        if "exists" in reason:
            return '文件已存在：要覆盖请显式传 overwrite=true（会先备份到 .dah_backups/）；或改用 sub=patch 做定点改'
        if "verify" in reason:
            return "写后语法校验失败且已回滚（文件未损坏）：修好语法再写，或传 verify=false 跳过校验（自担风险）"
        return "检查 path 是否在允许的根内（workspace/CWD/DATA_DIR）"
    if sub == "patch":
        if "anchor-not-found" in reason:
            return "锚点没命中：先 sub=read 看真实文本（注意缩进/行尾），再拿原样片段当 anchor"
        if "anchor-ambiguous" in reason:
            return '锚点命中多处、未改动文件：换更长的 anchor，或传 occurrence=1/2/3 指定第几处'
        return "先用 sub=read 确认目标行，再重新取 anchor"
    if sub == "test":
        return "确认 pytest 可用、paths 指向真实测试文件"
    if sub in ("read", "explain", "run", "lint"):
        return "确认 path 相对 workspace 存在（先 sub=map 看有哪些文件）"
    return ""


def _code_root(params: dict[str, Any], task: str = "") -> tuple[Path | None, str, bool]:
    """解析 code action 的工作区根：workspace > path(绝对) > 从 task 推断路径。

    返回 (root, 错误提示, 是否由 task 推断)。
    """
    workspace = full._as_text(params.get("workspace"))
    if workspace:
        return Path(workspace), "", False
    raw_path = full._as_text(params.get("path"))
    if raw_path and Path(raw_path).is_absolute():
        candidate = Path(raw_path)
        return (candidate if candidate.is_dir() else candidate.parent), "", False
    inferred_root, inferred_name = _infer_target(task)
    if inferred_root is not None:
        if inferred_name and not raw_path:
            params["path"] = inferred_name
        return inferred_root, "", True
    return None, (
        "code 需要 params.workspace（工作区路径），或在 task/params.path 里给一个可定位的文件路径"
    ), False


def _act_code(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    try:
        from . import codeops  # 局部导入：模块缺失只降级 code，不影响其它 action
    except ImportError as exc:
        return _payload(False, f"代码能力不可用（{exc}）", next_="检查 dah/codeops.py 是否存在；或用其它 action")

    explicit_sub = (full._as_text(params.get("sub")) or "").lower()
    subs = ("map", "read", "explain", "search", "symbols", "write", "patch", "test",
            "trace", "refs", "run", "apply", "lint")
    if explicit_sub and explicit_sub not in subs:
        return _payload(False, f"code 不支持 sub={explicit_sub}", next_="sub 取 " + "/".join(subs), data={})
    root, message, inferred = _code_root(params, task)
    if root is None:
        return _payload(False, message, next_='示例：{"action":"code","params":{"sub":"map","workspace":"."}}')
    # 任务文本里给的是「文件」且没指定 sub → 默认解释该文件（比列目录更贴近意图）
    sub = explicit_sub or "map"
    if inferred and not explicit_sub and full._as_text(params.get("path")):
        sub = "explain"
    path = full._as_text(params.get("path"))
    symbol = full._as_text(params.get("symbol"))
    # code(test) 的默认超时提前算好：后面的失败/重试提示要用它，不能让其它 sub 触发 NameError
    test_timeout = full._as_int(params.get("timeout"), 300, minimum=10, maximum=900)
    key: list[str] = []
    evidence: list[str] = []
    if inferred:
        evidence.append(f"工作区由任务文本里的路径推断：{root}")
    try:
        if sub == "map":
            result = codeops.map_workspace(
                root,
                limit=full._as_int(params.get("limit"), 60, minimum=1, maximum=400),
                max_depth=full._as_int(params.get("max_depth"), 5, minimum=1, maximum=12),
            )
            for item in (result.get("files") or [])[:12]:
                key.append(f"{item.get('path')} ({item.get('lines')} 行, {item.get('kind')})")
            counts = result.get("counts") or {}
            evidence.append("文件类型：" + ", ".join(f"{name}={value}" for name, value in list(counts.items())[:6]))
            if result.get("entrypoints"):
                evidence.append("入口：" + "、".join(str(item) for item in result["entrypoints"][:3]))
        elif sub in ("read", "explain"):
            if not path:
                return _payload(False, f"code({sub}) 需要 params.path", next_='传工作区相对路径，如 {"path":"main.py"}')
            start = params.get("start")
            end = params.get("end")
            if sub == "read":
                result = codeops.read_target(
                    root,
                    path,
                    symbol=symbol,
                    start=int(start) if isinstance(start, int) or str(start or "").isdigit() else None,
                    end=int(end) if isinstance(end, int) or str(end or "").isdigit() else None,
                    limit=full._as_int(params.get("limit"), 120, minimum=1, maximum=400),
                )
                for line_no, line in enumerate(str(result.get("text") or "").splitlines()[:24], start=1):
                    key.append(f"{line_no}| {line}")
                evidence.append(f"行范围 {result.get('span')} / 共 {result.get('total_lines')} 行")
            else:
                result = codeops.explain(root, path, symbol=symbol)
                if result.get("signature"):
                    key.append(f"签名：{_clip(str(result['signature']), 180)}")
                if result.get("doc"):
                    key.append(f"文档：{_clip(str(result['doc']), 160)}")
                params_text = ", ".join(
                    f"{item.get('name')}: {item.get('annotation') or '?'}" for item in (result.get("params") or [])[:8]
                )
                if params_text:
                    key.append(f"参数：{params_text}")
                complexity = result.get("complexity")
                if isinstance(complexity, dict):
                    parts = [
                        f"{name}={value}" for name, value in complexity.items() if name != "score"
                    ][:6]
                    score = complexity.get("score")
                    key.append("复杂度：" + " ".join(parts) + (f"（score={score}）" if score is not None else ""))
                else:
                    key.append(f"复杂度：{complexity}")
                if result.get("calls"):
                    key.append("调用：" + "、".join(str(item) for item in result["calls"][:8]))
                for note in (result.get("notes") or [])[:2]:
                    key.append(str(note))
                if result.get("summary"):
                    evidence.append(_clip(str(result["summary"]), 160))
        elif sub == "search":
            query = full._as_text(params.get("query")) or str(task or "")
            if not query:
                return _payload(False, "code(search) 需要 params.query", next_='如 {"query":"def main"}')
            result = codeops.search_code(
                root,
                query,
                regex=full._as_bool(params.get("regex")),
                glob=full._as_text(params.get("glob")),
                limit=full._as_int(params.get("limit"), 20, minimum=1, maximum=100),
                context=full._as_int(params.get("context"), 0, minimum=0, maximum=5),
                word=full._as_bool(params.get("word")),
                lang=full._as_text(params.get("lang")),
                count_only=full._as_bool(params.get("count_only")),
            )
            count_only = full._as_bool(params.get("count_only"))
            if count_only:
                for item in (result.get("files") or [])[:12]:
                    key.append(f"{item.get('path')}  ×{item.get('count')}")
            for item in (result.get("matches") or [])[:12]:
                flag = " [定义]" if item.get("is_definition") else ""
                key.append(f"{item.get('path')}:{item.get('line')}{flag}: "
                           f"{_clip(str(item.get('text')), 140)}")
                if item.get("before") or item.get("after"):
                    for row in (item.get("before") or [])[-1:]:
                        if str(row).strip():
                            key.append(f"  ↑ {_clip(str(row), 120)}")
                    for row in (item.get("after") or [])[:1]:
                        if str(row).strip():
                            key.append(f"  ↓ {_clip(str(row), 120)}")
            evidence.append(f"命中 {result.get('total')} 处、{result.get('files_hit')} 个文件")
            if result.get("truncated"):
                evidence.append("结果被截断（加大 limit 或加 glob/lang 收窄）")
        elif sub == "symbols":
            from . import codetrace

            result = codetrace.list_symbols(
                root,
                query=full._as_text(params.get("query")),
                lang=full._as_text(params.get("lang")),
                limit=full._as_int(params.get("limit"), 30, minimum=1, maximum=200),
            )
            for item in (result.get("symbols") or [])[:14]:
                key.append(f"{item.get('kind')} {item.get('name')} — "
                           f"{item.get('file')}:{item.get('line')}  "
                           f"{_clip(str(item.get('signature')), 90)}")
            for path_item in (result.get("by_file") or [])[:5]:
                key.append(f"  {path_item.get('path')}  ×{path_item.get('count')}")
            evidence.append(f"符号 {result.get('total')} 个，"
                            f"按类型：{result.get('by_kind')}")
            if result.get("approx"):
                evidence.append("非 Python 部分是正则近似")
        elif sub == "write":
            if not path:
                return _payload(False, "code(write) 需要 params.path", next_='再传 params.content（完整文件内容）')
            content = params.get("content")
            if not isinstance(content, str):
                content = full._as_text(params.get("text"))
            if not isinstance(content, str) or not content:
                return _payload(False, "code(write) 需要 params.content（完整文件内容）", next_="补 content 后重试；覆盖写需 overwrite=true")
            result = codeops.write_file(
                root,
                path,
                content,
                overwrite=full._as_bool(params.get("overwrite")),
                verify=full._as_bool(params.get("verify"), True),
            )
            key.append(f"路径：{result.get('path')}（{result.get('bytes')} 字节）")
            verification = result.get("verification") or {}
            if verification.get("kind"):
                key.append(
                    f"校验 {verification.get('kind')}: "
                    + ("通过" if verification.get("ok") else "失败 " + str(verification.get("error")))
                )
            if result.get("backup"):
                evidence.append(f"备份：{result['backup']}")
        elif sub == "patch":
            if not path:
                return _payload(False, "code(patch) 需要 params.path", next_="再传 anchor 与 replacement")
            anchor = params.get("anchor") if isinstance(params.get("anchor"), str) else ""
            replacement = params.get("replacement") if isinstance(params.get("replacement"), str) else ""
            if not anchor:
                return _payload(False, "code(patch) 需要 params.anchor（要替换的原文片段）", next_='示例：{"anchor":"return None","replacement":"return 0"}')
            result = codeops.patch_file(
                root,
                path,
                anchor,
                replacement,
                occurrence=full._as_int(params.get("occurrence"), 0, minimum=0, maximum=99),
                verify=full._as_bool(params.get("verify"), True),
            )
            key.append(f"命中 {result.get('occurrences')} 处，应用 {result.get('applied')} 处")
            verification = result.get("verification") or {}
            if verification.get("kind"):
                key.append(
                    f"校验 {verification.get('kind')}: "
                    + ("通过" if verification.get("ok") else "失败（已回滚，文件未改）")
                )
            elif int(result.get("occurrences") or 0) > 1:
                key.append("多处命中：未改动文件（换更精确的 anchor，或指定 occurrence）")
            if result.get("diff_preview"):
                key.extend(str(line) for line in (result["diff_preview"] or [])[:3])
        elif sub == "test":
            # `paths` 与 `target` 都认：文档里写的是 paths（可传列表，只跑改过的几个文件），
            # 实现原来只读 target —— 模型传 paths 会被**静默忽略**，于是跑全量并撞超时。
            raw_paths = params.get("paths")
            if isinstance(raw_paths, str):
                targets: list[str] = [item for item in raw_paths.replace(",", " ").split() if item]
            elif isinstance(raw_paths, list):
                targets = [str(item) for item in raw_paths if str(item).strip()]
            else:
                targets = []
            single = full._as_text(params.get("target")) or full._as_text(params.get("path"))
            if single:
                targets = [single] + [item for item in targets if item != single]
            if not targets:
                targets = ["tests"]
            result = codeops.run_tests(
                root,
                target=targets if len(targets) > 1 else targets[0],
                timeout=test_timeout,
                tb=full._as_text(params.get("tb")) or "short",
                extra_args=full._as_str_list(params.get("extra_args")),
            )
            skipped = result.get("skipped")
            skip_text = f" skipped={skipped}" if skipped else ""
            key.append(f"pytest：passed={result.get('passed')} failed={result.get('failed')} "
                       f"errors={result.get('errors')}{skip_text} exit={result.get('exit_code')}")
            if result.get("counts_source") == "text":
                key.append("计数来自摘要文本（junit-xml 没读到）：要是摘要被 -qq 吃掉，数字可能不准")
            key.append(f"目标：{'、'.join(targets[:4])}{'…' if len(targets) > 4 else ''}（timeout={test_timeout}s）")
            if result.get("note") == "timeout":
                # 超时时只给一堆点数是没用的：必须说清「跑到哪了」和「下次怎么跑得完」
                elapsed = int((result.get("duration_ms") or 0) / 1000)
                key.append(
                    f"已跑满 {elapsed}s 被超时中断：没有拿到计数，这批结果不能当通过"
                )
            failures = result.get("failures") or []
            for item in failures[:8]:
                where = f"{item.get('file')}:{item.get('line')}" if item.get("line") else item.get("file")
                key.append(f"{item.get('kind').upper()} {item.get('nodeid')} @ {where}"
                           f" → {_clip(item.get('message'), 140)}")
            for trace in (result.get("traces") or [])[:3]:
                inner = trace.get("innermost") or {}
                exception = trace.get("exception") or {}
                if inner:
                    key.append(f"出错行 {inner.get('file')}:{inner.get('line')} in {inner.get('func')}"
                               f"（{exception.get('type')}：{_clip(exception.get('message'), 80)}）")
                    if inner.get("source"):
                        key.append(f"    {_clip(inner.get('source'), 120)}")
            if not failures:
                for line in str(result.get("tail") or "").splitlines()[-5:]:
                    key.append(_clip(line, 160))
        elif sub == "trace":
            from . import codetrace

            raw = (full._as_text(params.get("text")) or full._as_text(params.get("traceback"))
                   or str(task or ""))
            result = codetrace.parse_error_text(
                raw, root, context=full._as_int(params.get("context"), 2, minimum=0, maximum=20))
            if not result.get("ok"):
                return _payload(False, f"traceback 解析失败：{result.get('hint')}",
                                next_="把完整 traceback（含 Traceback (most recent call last)）粘进 params.text")
            exception = result.get("exception") or {}
            key.append(f"异常：{exception.get('type')}：{_clip(exception.get('message'), 160)}")
            for frame in (result.get("frames") or [])[-6:]:
                flag = "" if frame.get("in_project") else "  (外部)"
                key.append(f"{frame.get('file')}:{frame.get('line')} in {frame.get('func')}{flag}")
                if frame.get("source"):
                    key.append(f"    {_clip(frame.get('source'), 120)}")
            innermost = result.get("innermost_project") or {}
            for line in (innermost.get("context") or [])[:8]:
                key.append(f"  {_clip(line, 140)}")
            if len(result.get("chain") or []) > 1:
                key.append(f"异常链 {len(result['chain'])} 层（最后一层是根因）")
        elif sub == "refs":
            from . import codetrace

            name = full._as_text(params.get("symbol")) or str(task or "").strip()
            if not name:
                return _payload(False, "code(refs) 需要 params.symbol（要找哪个函数/类）",
                                next_='如 {"sub":"refs","symbol":"resolve_in_root","workspace":"."}')
            result = codetrace.find_references(
                root, name, limit=full._as_int(params.get("limit"), 12, minimum=1, maximum=60))
            if not result.get("ok"):
                return _payload(False, f"没找到符号 {name}：{result.get('note')}",
                                next_="确认拼写；或改用 sub=search 做正则/文本检索", data=result)
            for item in (result.get("definitions") or [])[:4]:
                key.append(f"定义 {item.get('kind')} {item.get('file')}:{item.get('line')}")
            for item in (result.get("calls") or [])[:8]:
                key.append(f"调用 {item.get('file')}:{item.get('line')}  {_clip(item.get('source'), 110)}")
            tests = result.get("tests") or []
            if tests:
                key.append(f"相关测试：{', '.join(tests[:4])}")
            if result.get("approx"):
                key.append("口径：非 Python / AST 未命中，已退回词边界文本扫描（可能误报同名局部变量）")
        elif sub == "apply":
            diff_text = full._as_text(params.get("diff")) or str(task or "")
            if not diff_text.strip():
                return _payload(
                    False,
                    "code(apply) 需要 params.diff（unified diff 文本）",
                    next_='先 dry-run 看能不能对齐：{"sub":"apply","workspace":".","dry_run":true,"diff":"--- a/x.py\\n+++ b/x.py\\n@@ -1,3 +1,3 @@"}',
                )
            result = codeops.apply_diff(
                root,
                diff_text,
                dry_run=full._as_bool(params.get("dry_run"), False),
                allow_offset=full._as_int(params.get("allow_offset"), 200, minimum=0, maximum=5000),
                create_new=full._as_bool(params.get("create_new"), False),
            )
            for item in (result.get("files") or [])[:8]:
                applied = int(item.get("hunks_applied") or 0)
                failed = int(item.get("hunks_failed") or 0)
                backup = item.get("backup")
                key.append(
                    f"{item.get('path')} hunk {applied}/{applied + failed}"
                    + (f" · 备份 {Path(str(backup)).name}" if backup else "")
                )
            for item in (result.get("errors") or [])[:4]:
                key.append("错：" + _clip(str(item), 150))
        elif sub == "lint":
            targets = full._as_str_list(params.get("paths"))
            if not targets:
                single = full._as_text(params.get("path"))
                if single:
                    targets = [single]
            if not targets:
                return _payload(
                    False,
                    "code(lint) 需要 params.paths 或 params.path（要检查哪些文件）",
                    next_='如 {"sub":"lint","workspace":".","paths":["dah/context/packer.py"]}',
                )
            result = codeops.lint_check(
                targets,
                root=str(root),
                max_items=full._as_int(params.get("max_items"), 20, minimum=1, maximum=200),
            )
            counts = result.get("counts") or {}
            key.append(f"backend={result.get('backend')} · " + ", ".join(
                f"{name}={value}" for name, value in list(counts.items())[:6]))
            for file_name, items in list((result.get("files") or {}).items())[:4]:
                for item in (items or [])[:3]:
                    key.append(
                        f"{file_name}:{item.get('line')} {item.get('code')} "
                        f"{_clip(str(item.get('message')), 90)}"
                    )
        else:  # run
            if not path:
                return _payload(False, "code(run) 需要 params.path（脚本路径）", next_='如 {"sub":"run","path":"main.py"}')
            result = codeops.run_script(
                root,
                path,
                args=full._as_str_list(params.get("args")),
                timeout=full._as_int(params.get("timeout"), 60, minimum=5, maximum=900),
            )
            key.append(f"exit={result.get('exit_code')} 用时 {result.get('duration_ms')}ms")
            for line in str(result.get("stdout_tail") or "").splitlines()[-5:]:
                key.append(_clip(line, 160))
            stderr_tail = str(result.get("stderr_tail") or "").strip()
            if stderr_tail and result.get("exit_code"):
                key.append("stderr: " + _clip(stderr_tail.splitlines()[-1], 160))
    except ValueError as exc:
        return _payload(False, f"code({sub}) 参数错误：{exc}", next_="路径必须在工作区内；检查 workspace/path")
    ok = bool(result.get("ok"))
    # 测试跑完但没过 ≠ 工具失败：exit_code 有值就说明 pytest 真的执行了。
    # 不区分这两件事，模型会以为 code 工具坏了，然后去瞎修工具而不是修代码。
    tested = sub == "test" and result.get("exit_code") is not None
    # 超时更不等于「测试挂了」：连计数都没拿到，什么结论都下不了。
    timed_out = bool(result.get("note") == "timeout")
    if not ok and timed_out:
        elapsed = int((result.get("duration_ms") or 0) / 1000)
        conclusion = (
            f"测试没跑完：{elapsed}s 被超时中断（timeout={test_timeout if sub == 'test' else '?'}s），"
            "没有拿到任何计数——不能当成通过，也不能当成失败"
        )
    elif not ok and tested:
        conclusion = (f"测试跑完但未通过：passed={result.get('passed')} "
                      f"failed={result.get('failed')} errors={result.get('errors')}"
                      f"（exit={result.get('exit_code')}）")
    elif not ok:
        # errors[] 是子命令的具体原因（比如 diff 哪个 hunk 对不上），不能因为没 error 字段就说"未知原因"
        reason = _code_fail_reason(result)
        conclusion = f"code({sub}) 失败：{_clip(str(reason), 140)}"
    else:
        conclusion = {
            "map": f"工作区地图：{len(result.get('files') or [])} 个文件（root={result.get('root')}）",
            "read": f"读取 {result.get('path')} 行 {result.get('span')}",
            "explain": f"结构解读 {result.get('path')}::{result.get('symbol') or '文件级'}",
            "search": f"代码检索「{result.get('query')}」命中 {result.get('total')} 处"
                      f"（{result.get('files_hit')} 个文件）",
            "symbols": f"符号索引：{result.get('total')} 个"
                       f"（{[f'{k}×{v}' for k, v in (result.get('by_kind') or {}).items()][:4]}）",
            "write": f"写入 {result.get('path')} 成功",
            "patch": f"锚点补丁 {result.get('path')} 成功（命中 {result.get('occurrences')} 处）",
            "test": (f"跑测试通过（passed={result.get('passed')}"
                     f"{'' if result.get('passed') is not None else '，但没拿到计数'}）"),
            "trace": f"traceback 定位：{(result.get('innermost_project') or {}).get('file')}"
                     f":{(result.get('innermost_project') or {}).get('line')}"
                     f"（{len(result.get('frames') or [])} 帧）",
            "refs": f"符号 {result.get('symbol')}：定义 {len(result.get('definitions') or [])} 处、"
                    f"调用 {len(result.get('calls') or [])} 处",
            "apply": f"应用 diff：{len(result.get('files') or [])} 个文件成功"
                     + ("（dry-run，未落盘）" if result.get("dry_run") else ""),
            "lint": _clip(str(result.get("summary") or "静态检查完成"), 160),
            "run": f"运行 exit={result.get('exit_code')}",
        }[sub]
    if not ok and not tested and not timed_out:
        # 关键行与结论必须用**同一个**取因逻辑：否则会出现
        # 「结论：…失败：b: not-found」+「关键：失败：未知原因」这种自相矛盾的输出（第 40 轮实测）。
        key.insert(0, "失败：" + _clip(str(_code_fail_reason(result)), 180))
    if timed_out:
        next_ = (
            f"两条路：① paths=[\"tests/test_x.py\"] 只跑相关文件（秒级）；"
            f"② timeout 加大（当前 {test_timeout if sub == 'test' else 300}s，最大 900s）。"
            "超时结果不能当通过"
        )
    elif tested:
        next_ = ("按 FAILED 行的 file:line 用 code(read) 看上下文 → code(patch) 改 → "
                 "code(test) 复跑；只要计数可传 tb=line 省 token")
    elif ok:
        # 成功时的下一步要说「怎么确认/怎么回退」，不是「先 dry_run」——那是对失败说的。
        next_ = {
            "write": "改完用 sub=test 或 sub=lint 确认；旧版本在 .dah_backups/ 下可回滚",
            "patch": "改完用 sub=test 或 sub=lint 确认；旧版本在 .dah_backups/ 下可回滚",
            "apply": "改完用 sub=test 或 sub=lint 确认；每个文件都留了 .bak-dah 备份可回滚",
            "test": "通过只证明这些用例过；要覆盖更多路径传 paths 或换 target",
            "lint": "只报静态问题，不代表逻辑正确；修完再 sub=lint 复核",
            "map": "要看某个文件用 sub=read/explain；改代码先 sub=search 或 sub=symbols 定位",
        }.get(sub, "")
    else:
        # 失败时的「下一步」必须**针对这次失败**：通用的"看 log、换 sub"等于没说，
        # 模型会反复换参数重试（第 40 轮实测：apply 报 not-found 却只给通用建议）。
        next_ = _code_fail_next(sub, result, root) or "要更多内容看 log；补充参数可换 sub；写改都带备份与语法校验"
    return _payload(
        ok,
        _clip(conclusion, 200),
        key=key,
        evidence=evidence,
        next_=next_,
        data=result,
    )


def _looks_like_expression(text: str) -> bool:
    """整段文本是否本身就是可计算的算式（不含自然语言）。

    判据（都要满足）：
    - 去掉空白后**全部**字符落在表达式允许集里（`0-9 . + - * / % ( ) _ , 字母`）；
    - 含运算符（`+ * / %` 或 `**`）**或**白名单函数名（sqrt/round/min/max/sum/abs）；
      注意**不含单独的 `-`**：日期 `2026-11`、区间 `10-20` 都只有减号。
    - 不是日期形态（`YYYY-M`、`M-D`）也不是纯 `数字-数字` 区间；
    - 长度 ≥3，且有数字。
    """
    compact = re.sub(r"\s+", "", str(text or ""))
    if len(compact) < 3:
        return False
    if not re.fullmatch(r"[0-9.+\-*/%()a-zA-Z_,]+", compact):
        return False
    if not re.search(r"\d", compact):
        return False
    # 排除日期 / 区间：整个串就是「数字-数字」结构
    if re.fullmatch(r"\d{1,4}-\d{1,2}(-\d{1,2})?", compact):
        return False
    has_strong_operator = bool(re.search(r"[+*/%]|\*\*", compact))
    has_function = bool(re.search(r"sqrt|round|min|max|sum|abs|pi", compact, re.I))
    return has_strong_operator or has_function


def _extract_expression(text: str) -> str:
    """从整句自然语言里抽出可计算的表达式片段。

    场景：模型只传 `task`（例如「算一下 12% * 300」），路由正确选中 calc，但整句拿去
    eval 会报「不认识的字符：'算'」（第 66 轮冷启动 MCP 测试实测）。

    先处理**中文数学句式**（这几类有确定语义，不能靠"取最长片段"猜）：

    | 句式 | 转成 |
    |---|---|
    | `300 的 18% 是多少` | `300*18%` |
    | `1.05 的 12 次方等于几` | `1.05**12` |
    | `2 的平方` / `3 的立方` | `2**2` / `3**3` |
    | `根号 2` / `2 开方` | `sqrt(2)` |

    其余情况走保守策略：只保留"看起来是表达式"的字符，取最长且含运算符的一段；
    抽不出来就返回空串，让调用方沿用原文（保持原有报错行为）。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    compact = re.sub(r"\s+", " ", raw)
    # --- 1) 中文数学句式（确定性优先）---
    number = r"(\d+(?:\.\d+)?)"
    match = re.search(number + r"\s*的\s*" + number + r"\s*%", compact)
    if match:
        return f"{match.group(1)}*{match.group(2)}%"
    match = re.search(number + r"\s*的\s*" + number + r"\s*次方", compact)
    if match:
        return f"{match.group(1)}**{match.group(2)}"
    match = re.search(number + r"\s*的\s*平方", compact)
    if match:
        return f"{match.group(1)}**2"
    match = re.search(number + r"\s*的\s*立方", compact)
    if match:
        return f"{match.group(1)}**3"
    match = re.search(r"根号\s*" + number, compact)
    if match:
        return f"sqrt({match.group(1)})"
    match = re.search(number + r"\s*开方", compact)
    if match:
        return f"sqrt({match.group(1)})"
    # --- 2) 保守抽取 ---
    # 先把白名单函数名与常量替换成占位（避免被中文字符切碎）
    names = ("sqrt", "round", "min", "max", "sum", "abs", "pi", "e")
    masked = compact
    placeholders: dict[str, str] = {}
    for index, name in enumerate(names):
        token = f"\x00{index}\x00"
        pattern = rf"(?<![a-z]){re.escape(name)}(?![a-z])"
        if re.search(pattern, masked, re.I):
            placeholders[token] = name
            masked = re.sub(pattern, token, masked, flags=re.I)
    # 只留下表达式的合法字符（含占位符的 \x00N\x00 形式）
    allowed = re.compile(r"[0-9.+\-*/%() \t\x00]")
    segments: list[str] = []
    current: list[str] = []
    for char in masked:
        if allowed.match(char):
            current.append(char)
        else:
            if current:
                segments.append("".join(current))
                current = []
    if current:
        segments.append("".join(current))
    # 还原占位符
    restored: list[str] = []
    for segment in segments:
        for token, name in placeholders.items():
            segment = segment.replace(token, name)
        restored.append(segment.strip())
    # 取最长的、且真的含运算符或函数的那一段
    candidates = [item for item in restored if item]
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (-len(item), item))
    best = candidates[0]
    if not re.search(r"[+\-*/%]|sqrt|round|min|max|sum|abs", best):
        return ""
    # 把占位符留下的 \x00 残渣去掉
    best = re.sub(r"\x00\d+\x00", "", best).strip()
    return best if re.search(r"\d", best) else ""


def _act_calc(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    try:
        from . import calc as calclib
    except ImportError as exc:
        return _payload(False, f"计算能力不可用（{exc}）", next_="检查 dah/calc.py 是否存在；或用 research/think 代替")

    exprs = full._as_str_list(params.get("exprs"))
    expr = full._as_text(params.get("expr")) or full._as_text(params.get("text"))
    # 只有"表达式是从 task 里来的"才需要抽取：`params.expr` 是用户**显式给的表达式**，
    # 原样算才对（第 66 轮：无差别抽取把 `round(0.125, 2)` 拆坏成"表达式不完整"）。
    from_task = False
    if not exprs and not expr and task:
        expr = str(task)
        from_task = True
    prec: int | None = None
    if params.get("prec") is not None:
        prec = full._as_int(params.get("prec"), 12, minimum=1, maximum=34)
    if exprs:
        result = calclib.evaluate_many(exprs, labels=full._as_str_list(params.get("labels")) or None, prec=prec)
        key = [f"{row.get('label') or row.get('expr')} = {row.get('display')}"
               for row in result.get("rows", [])[:12] if row.get("ok")]
        for row in result.get("rows", []):
            if not row.get("ok"):
                key.append(f"失败：{row.get('expr')} → {row.get('error')}")
        summed = int(result.get("summed") or 0)
        if summed:
            key.append(f"合计 = {result.get('sum_display')}（{summed} 项可加总）")
            conclusion = (
                f"批量计算 {len(exprs)} 项，失败 {result.get('failed')} 项，"
                f"合计 {result.get('sum_display')}"
            )
        else:
            # 一项都没成功：不许报「合计 0」（那是把"没有结果"伪装成一个数）
            key.append("没有可加总的项（全部失败），不提供合计")
            conclusion = f"批量计算 {len(exprs)} 项，全部失败，没有合计值"
        return _payload(
            bool(result.get("ok")),
            conclusion,
            key=key,
            evidence=["Decimal 精确计算（非浮点）"],
            next_="有失败项就逐个修表达式",
            data=result,
        )
    if not expr:
        return _payload(False, "calc 需要 params.expr（单条）或 params.exprs（多条）", next_='示例：{"action":"calc","params":{"expr":"12% * 300"}}')
    # 只传 task（不传 params.expr）时，task 往往是整句自然语言：
    #   路由把「算一下 12% * 300」正确选到 calc，但直接拿去 eval 会报
    #   「不认识的字符：'算'」（第 66 轮冷启动 MCP 测试实测）。
    # 所以**只在表达式来自 task 时**从文本里抽出算式；`params.expr` 原样使用。
    if from_task:
        expr = _extract_expression(expr) or expr
    result = calclib.evaluate(expr, prec=prec)
    ok = bool(result.get("ok"))
    return _payload(
        ok,
        f"{_clip(str(result.get('expr')), 120)} = {result.get('display')}" if ok else f"计算失败：{result.get('error')}",
        key=[f"value={result.get('value')}"] if ok else [],
        evidence=["Decimal 精确计算（非浮点）；支持 + - * / // % ** 与 sqrt/round/min/max/sum/pi/e"],
        next_="要合计多条用 params.exprs；括号/未知名字会明确报错" if ok else "检查括号、未知名字（只支持 pi、e 与白名单函数）、除零",
        data=result,
    )


def _act_learn(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    try:
        from . import experag
    except ImportError as exc:
        return _payload(False, f"经验 RAG 不可用（{exc}）", next_="检查 dah/experag.py；经验检索可先用 action=recall")

    sub = (full._as_text(params.get("sub")) or "capture").lower()
    subs = ("capture", "search", "stats", "index", "govern", "prune", "maintain")
    if sub not in subs:
        return _payload(False, f"learn 不支持 sub={sub}", next_="sub 取 " + "/".join(subs), data={})
    limit = full._as_int(params.get("limit"), 6, minimum=1, maximum=30)
    if sub == "capture":
        text = str(task or full._as_text(params.get("task")) or full._as_text(params.get("text")))
        if not text:
            return _payload(False, "learn(capture) 需要 task（这次做了什么）", next_='示例：{"sub":"capture","task":"修复导入错误","result":"ok"}')
        result = experag.capture(
            task=text,
            task_type=full._as_text(params.get("task_type")) or "task",
            result=full._as_text(params.get("result")) or "ok",
            project_key=full._as_text(params.get("project_key")),
            workspace=full._as_text(params.get("workspace")),
            lessons=[],
            fixes=full._as_str_list(params.get("fixes")),
            notes=full._as_str_list(params.get("notes")),
        )
        return _payload(
            bool(result.get("ok")),
            f"经验沉淀：记录 {result.get('recorded')} 条、索引 {result.get('indexed')} 条",
            key=[f"轨迹 {result.get('trajectory_id')}"] if result.get("trajectory_id") else [],
            evidence=[str(result.get("note") or "")] if result.get("note") else [],
            next_="之后同类任务会命中这条经验；用 sub=search 验证",
            data=result,
        )
    if sub == "search":
        query = full._as_text(params.get("query")) or str(task or full._as_text(params.get("text")))
        if not query:
            return _payload(False, "learn(search) 需要 params.query", next_='如 {"sub":"search","query":"导入报错"}')
        result = experag.search(query, kind=full._as_text(params.get("kind")), limit=limit)
        hits = result.get("hits") or []
        key = [f"{hit.get('kind')}/{hit.get('id')}：{_clip(str(hit.get('title') or hit.get('text')), 140)}" for hit in hits[:6]]
        return _payload(
            bool(result.get("ok")),
            f"经验检索「{_clip(query, 60)}」命中 {len(hits)} 条",
            key=key,
            evidence=[f"库：{result.get('db')}"],
            next_="命中经验要按条件判断适用性，不要照抄",
            data=result,
        )
    if sub == "index":
        result = experag.index_all()
        return _payload(True, f"经验索引重建：{result.get('docs') or result.get('indexed') or 0} 条", key=[], evidence=[str(result.get("db") or "")], next_="再 sub=search 验证命中", data=result)
    if sub == "prune":
        keep = full._as_int(params.get("keep"), 800, minimum=50, maximum=5000)
        confirmed = full._as_bool(params.get("confirm"))
        # 无 confirm 只**预演**：旧实现直接删（第 39 轮实测一次调用删掉 153 条文档），
        # 违反项目自己的"删除类操作需 confirm=true"规矩。
        result = experag.prune(keep=keep, dry_run=not confirmed)
        removed = result.get("removed", result.get("dropped"))
        removed_text = removed if isinstance(removed, int) else 0
        if not confirmed:
            return _payload(
                True,
                f"预演：保留 {result.get('kept')} 条，将删除 {removed_text} 条（未执行）",
                key=[f"当前 {result.get('before')} 条 → keep={keep}", "确认无误后加 confirm=true 才真删"],
                evidence=[f"db={result.get('db')}"] if result.get("db") else [],
                next_='要真删请传 {"sub":"prune","keep":800,"confirm":true}（不可撤销）',
                data=result,
            )
        return _payload(
            bool(result.get("ok", True)),
            f"经验索引裁剪：保留 {result.get('kept')} 条，删除 {removed_text} 条",
            key=[],
            evidence=[f"db={result.get('db')}"] if result.get("db") else [],
            next_='被删的文档可用 {"sub":"index"} 从经验库重建',
            data=result,
        )
    if sub == "maintain":
        # 巩固（consolidation）：一次调用把「治理 → 裁剪 → 重建索引 → 报告」做完。
        # 这是「边学边做」里缺的那一环：capture/search 都有了，但没人**定期整理**，
        # 库会越积越脏、重复条目互相稀释排名。
        #
        # 预演（默认）**连索引都不重建**：实测 `experag.rebuild()` 有损——2 次 capture
        # 产生 5 条文档，rebuild 后只剩 3 条（有些文档不可从 ExperienceStore/LessonStore
        # 复现）。所以「只报告、不动数据」才是真预演；重建必须和治理/裁剪一样等 apply。
        keep = full._as_int(params.get("keep"), 2000, minimum=50, maximum=20000)
        apply = full._as_bool(params.get("apply")) or full._as_bool(params.get("confirm"))
        from .experience import ExperienceStore

        before = experag.stats()
        with ExperienceStore(paths.EXP_DB) as store:
            gov = store.governance(dry_run=not apply)
            exp_stats = store.stats()
        if apply:
            indexed = experag.index_all()
            pruned = experag.prune(keep=keep, dry_run=False)
            after = experag.stats()
        else:
            indexed = {}
            pruned = experag.prune(keep=keep, dry_run=True)
            after = before
        evicted = len(gov.get("deprecated") or [])
        removed = pruned.get("removed", pruned.get("dropped"))
        removed_text = removed if isinstance(removed, int) else 0
        total = exp_stats.get("experiences") or exp_stats.get("total") or 0
        lib_line = f"经验 {total} 条；检索库现有 {before.get('docs')} 条"
        lib_line += f" → 重建后 {after.get('docs')} 条" if apply else "（预演未重建）"
        key = [
            lib_line,
            f"治理{'已执行' if apply else '预演'}：淘汰 {evicted} 条低价值经验",
            f"裁剪{'已执行' if apply else '预演'}：keep={keep}，删除 {removed_text} 条索引文档",
        ]
        if not apply:
            key.append("重建索引有损（部分文档不可从经验库复现），所以预演不重建")
        return _payload(
            True,
            f"经验巩固完成（{'已写入' if apply else '预演：没动任何数据'}）",
            key=key,
            evidence=[f"db={paths.EXP_DB}", f"rag={before.get('db')}"],
            next_=(
                ""
                if apply
                else '要真执行传 {"sub":"maintain","apply":true,"keep":2000}（先看上面前两个数字再决定）'
            ),
            data={"indexed": indexed, "governance": gov, "prune": pruned,
                  "stats": exp_stats, "before": before, "after": after, "applied": apply},
        )
    if sub == "stats":
        result = experag.stats()
        key = [f"{name}={value}" for name, value in (result.get("kinds") or {}).items()]
        return _payload(True, f"经验库 {result.get('docs')} 条文档", key=key, evidence=[f"db={result.get('db')}"], next_="sub=search 检索；sub=index 重建", data=result)
    # govern：用 ExperienceStore 的治理（淘汰低价值经验）
    from .experience import ExperienceStore

    # 治理会写库（把经验标 deprecated），无 confirm 时只报告不执行。
    confirmed = full._as_bool(params.get("confirm"))
    with ExperienceStore(paths.EXP_DB) as store:
        report = store.governance(dry_run=not confirmed)
        stats = store.stats()
    deprecated_count = len(report.get("deprecated") or [])
    if not confirmed:
        return _payload(
            True,
            f"治理预演：{stats.get('experiences') or stats.get('total') or 0} 条，将淘汰 {deprecated_count} 条（未执行）",
            key=[f"{name}={value}" for name, value in list(stats.items())[:6]],
            evidence=[f"db={paths.EXP_DB}"],
            next_='要真执行请传 {"sub":"govern","confirm":true}',
            data=report,
        )
    return _payload(
        True,
        f"经验治理：{stats.get('experiences') or stats.get('total') or 0} 条，淘汰 {deprecated_count} 条",
        key=[f"{name}={value}" for name, value in list(stats.items())[:6]],
        evidence=[f"db={paths.EXP_DB}"],
        next_="被淘汰的经验不再返回；新经验靠 deliver/verify 自动沉淀",
        data={"governance": report, "stats": stats},
    )


# ---------------------------------------------------------------------------
# decode：解包 / 解码 / 编码识别 / 加壳与二进制取证（v0.7.0）
# ---------------------------------------------------------------------------
#: decode 的子命令（顺序即 help 展示顺序）
DECODE_SUBS: tuple[str, ...] = (
    "auto", "detect", "decode", "strings", "entropy", "xor", "hash",
    "archive", "bin", "pyc", "png", "pdf", "jwt", "technique",
    # v1.1：APK/安卓二进制（实现在 dah/apk/；挂这里而不是新开 action，
    # 是为了不动常驻 schema——31 个 action 的 enum 一个 token 都不加）
    "apk", "apk-list", "apk-read", "apk-extract", "apk-replace",
    "apk-repack", "apk-sign", "apk-verify", "apk-diff",
    "apk-arsc", "apk-arsc-find", "apk-arsc-patch",
    "apk-arsc-set", "apk-arsc-add", "apk-arsc-remove",
    "apk-dex", "apk-dex-find", "apk-dex-methods",
    "apk-dex-refs", "apk-dex-callers", "apk-dex-insns",
    # v1.2：安卓 .so（ELF）——段表/符号/VA↔偏移换算/dry-run patch（实现在 dah/apk/elf.py）
    "elf", "elf-sections", "elf-symbols", "elf-va", "elf-func", "elf-patch",
    "elf-reloc", "elf-reloc-at", "elf-reloc-sym",
)

#: APK 子命令（顺序即 help 顺序；`apk` 是默认解清单入口）
APK_SUBS: tuple[str, ...] = (
    "apk", "apk-list", "apk-read", "apk-extract", "apk-replace",
    "apk-repack", "apk-sign", "apk-verify", "apk-diff",
    "apk-arsc", "apk-arsc-find", "apk-arsc-patch",
    "apk-arsc-set", "apk-arsc-add", "apk-arsc-remove",
    "apk-dex", "apk-dex-find", "apk-dex-methods",
    "apk-dex-refs", "apk-dex-callers", "apk-dex-insns",
)

#: 单个输入文件读取上限（与 forensic.MAX_INPUT 对齐；超限只给统计并提示切片）
DECODE_MAX_BYTES = 32 * 1024 * 1024

#: 看起来像哈希值（决定 sub=hash 走识别还是走摘要计算）
_HASH_LIKE = re.compile(r"^[A-Fa-f0-9]{8,128}$|^\$[a-z0-9]{1,10}\$.+$", re.IGNORECASE)


def _decode_path(params: dict[str, Any]) -> Path | None:
    """解析 path/file 参数（绝对路径原样，相对路径按 workspace 或 CWD）。"""
    raw = full._as_text(params.get("path")) or full._as_text(params.get("file"))
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        workspace = full._as_text(params.get("workspace"))
        candidate = (Path(workspace) if workspace else Path.cwd()) / candidate
    return candidate


def _decode_hex(text: str) -> tuple[bytes, str]:
    """十六进制串 → bytes（容忍 0x / 空白 / 逗号 / 冒号 / 连字符分隔）。"""
    cleaned = re.sub(r"(?i)0x|[\s,;:_-]+", "", str(text or "")).strip()
    if not cleaned:
        return b"", "空十六进制输入"
    if len(cleaned) % 2:
        return b"", f"十六进制长度 {len(cleaned)} 是奇数（可能少了一位）"
    try:
        return bytes.fromhex(cleaned), ""
    except ValueError as exc:
        return b"", f"不是合法十六进制：{exc}"


def _decode_bytes(params: dict[str, Any], task: str) -> tuple[bytes, str, str]:
    """按 hex > path > text > task 的优先级取输入字节；返回 (data, label, error)。"""
    hex_input = full._as_text(params.get("hex"))
    if hex_input:
        data, error = _decode_hex(hex_input)
        return (data, "hex", "") if not error else (b"", "", error)
    path = _decode_path(params)
    if path is not None:
        if not path.exists():
            return b"", "", f"文件不存在：{path}"
        if not path.is_file():
            return b"", "", f"不是普通文件：{path}"
        try:
            size = path.stat().st_size
            if size > DECODE_MAX_BYTES:
                return b"", "", f"文件 {size} 字节超过上限 {DECODE_MAX_BYTES}（先切片或用 sub=strings）"
            return path.read_bytes(), path.name, ""
        except OSError as exc:
            return b"", "", f"读取失败：{exc}"
    text = full._as_text(params.get("text")) or full._as_text(params.get("data")) or str(task or "")
    if text:
        return text.encode("utf-8", "surrogatepass"), "text", ""
    return b"", "", "需要 params.path（文件）、params.text 或 params.hex（文本/十六进制）"


def _decode_text(params: dict[str, Any], task: str) -> tuple[str, str, str]:
    """取文本输入（path 读盘后按 UTF-8 解，失败降级 latin-1 并说明）。"""
    text = full._as_text(params.get("text")) or full._as_text(params.get("data"))
    if text:
        return text, "text", ""
    hex_input = full._as_text(params.get("hex"))
    if hex_input:
        data, error = _decode_hex(hex_input)
        if error:
            return "", "", error
        try:
            return data.decode("utf-8"), "hex", ""
        except UnicodeDecodeError:
            return data.decode("latin-1"), "hex", "按 latin-1 无损映射（非 UTF-8）"
    path = _decode_path(params)
    if path is not None:
        data, label, error = _decode_bytes(params, task)
        if error:
            return "", "", error
        try:
            return data.decode("utf-8"), label, ""
        except UnicodeDecodeError:
            return data.decode("latin-1"), label, "按 latin-1 无损映射（非 UTF-8）"
    raw = str(task or "")
    if raw:
        return raw, "task", ""
    return "", "", "需要 params.text（密文）、params.path（文件）或 params.hex"


def _decode_preview(text: str, limit: int = 220) -> str:
    """单行预览（换行/制表转义，便于塞进一行关键信息）。"""
    flat = str(text or "").replace("\r", "").replace("\n", "\\n").replace("\t", "\\t")
    return _clip(flat, limit)


def _has_cjk(text: str) -> bool:
    """是否含中日韩字符（用来区分「密文」与「一句人话」）。"""
    return any("\u4e00" <= char <= "\u9fff" for char in str(text or ""))


def _decode_size(count: int) -> str:
    """人类可读字节数。"""
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{count} B"


def _decode_outdir(params: dict[str, Any], stem: str) -> tuple[Path | None, str]:
    """解压目标目录：params.out 优先，默认 data/decode_out/<stem>；越界拒绝。

    允许的根：data 目录、当前工作目录、params.workspace（三选一之下）。
    理由：解压会写盘，绝不能因为一条路径参数把文件写到系统目录或别的项目里。
    """
    raw = full._as_text(params.get("out")) or full._as_text(params.get("outdir"))
    base = paths.DATA_DIR / "decode_out"
    target = Path(raw).expanduser() if raw else base / (stem or "archive")
    if not target.is_absolute():
        target = Path.cwd() / target
    resolved = target.resolve()
    allowed = [paths.DATA_DIR.resolve(), Path.cwd().resolve()]
    workspace = full._as_text(params.get("workspace"))
    if workspace:
        allowed.append(Path(workspace).expanduser().resolve())
    if not any(resolved == root or root in resolved.parents for root in allowed):
        return None, f"拒绝写到工作区/数据目录之外：{resolved}"
    return resolved, ""


def _decode_capture(payload: dict[str, Any], *, task: str, params: dict[str, Any], note: str) -> None:
    """真实解出内容/真正解压出文件时沉淀一条经验（失败静默，不影响结论）。"""
    workspace = full._as_text(params.get("workspace")) or str(Path.cwd())
    if not _capture_allowed(workspace):
        return
    try:
        from . import experag

        result = experag.capture(
            task=str(task or note)[:400],
            task_type="decode",
            result="ok",
            project_key=Path(workspace).name,
            workspace=workspace,
            notes=[note] if note else [],
        )
        if result.get("recorded"):
            payload.setdefault("key", []).append(f"经验已沉淀：{result.get('recorded')} 条（learn sub=search kind=experience）")
    except Exception as exc:  # noqa: BLE001 - 沉淀失败绝不影响结论
        payload.setdefault("key", []).append(f"经验沉淀跳过（{type(exc).__name__}）")


def _decode_technique(task: str, params: dict[str, Any], fx: Any, limit: int) -> dict[str, Any]:
    """sub=technique：列/搜技巧库，或把技巧批量写进经验库（seed）。"""
    if full._as_bool(params.get("seed"), False) or full._as_bool(params.get("index"), False):
        result = fx.seed_techniques()
        recorded = result.get("recorded")
        return _payload(
            bool(result.get("ok")),
            f"技巧库入库：写入 {recorded if recorded is not None else 0} 条，跳过 {result.get('skipped') or 0} 条",
            key=[f"库：{result.get('db')}"] if result.get("db") else [],
            evidence=[str(result.get("note") or "")] if result.get("note") else [],
            next_="之后用 learn sub=search query=<编码/壳关键词> kind=technique 检索",
            data=result,
        )
    query = (full._as_text(params.get("query")) or str(task or "")).strip().lower()
    items = list(fx.TECHNIQUES)
    if query:
        def _haystack(item: dict[str, Any]) -> str:
            parts = [str(item.get("id")), str(item.get("name")), str(item.get("notes"))]
            parts += [str(sig) for sig in (item.get("signals") or [])]
            parts += [str(step) for step in (item.get("steps") or [])]
            return " ".join(parts).lower()

        items = [item for item in items if query in _haystack(item)]
    key = [
        f"{item.get('id')}：{item.get('name')}｜"
        + ("；".join(str(step) for step in (item.get("steps") or [])[:2]) or "（无步骤）")
        for item in items[:limit]
    ]
    return _payload(
        True,
        f"技巧库 {len(fx.TECHNIQUES)} 条（筛={query or '全部'}，命中 {len(items)}）",
        key=key,
        evidence=["技巧库=确定性规则（信号→步骤），不是模型生发"],
        next_="seed=true 可批量写入经验库；命中技巧要按条件判断适用性",
        data={"total": len(fx.TECHNIQUES), "matched": [item.get("id") for item in items]},
    )


def _apk_path(params: dict[str, Any], task: str) -> Path | None:
    """取 APK 路径：params.path/file 优先；task 里形如 xxx.apk 的也认。"""
    path = _decode_path(params)
    if path is not None:
        return path
    raw = str(task or "").strip().strip('"').strip("'")
    if raw.lower().endswith((".apk", ".aab", ".apks", ".zip")):
        return Path(raw).expanduser()
    return None


def _apk_entry_text(data: dict[str, Any]) -> str:
    """read-entry 的正文（不同 kind 落在不同键上）。"""
    for name in ("xml", "text", "preview", "strings", "hex"):
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, list) and value:
            return "\n".join(str(item) for item in value)
    return ""


#: APK 子命令的必需参数（先校验参数再查文件：缺参是请求错误，不该等读盘才发现）
APK_REQUIRED: dict[str, tuple[str, str, str]] = {
    "apk-read": ("name", "apk-read 需要 params.name（要读哪个条目）",
                 '示例：{"sub":"apk-read","path":"app.apk","name":"AndroidManifest.xml"}'),
    "apk-extract": ("out", "apk-extract 需要 params.out（解到哪个目录）",
                    '示例：{"sub":"apk-extract","path":"app.apk","out":"data/apk_out"}'),
    "apk-replace": ("changes", "apk-replace 需要 params.changes（{条目名: 新内容}）",
                    '示例：{"sub":"apk-replace","path":"app.apk","out":"mod.apk",'
                    '"changes":{"assets/x.json":"{}"}}'),
    "apk-repack": ("out", "apk-repack 需要 params.out（输出文件）",
                   '示例：{"sub":"apk-repack","path":"app.apk","out":"new.apk"}'),
    "apk-sign": ("out", "apk-sign 需要 params.out（签好写到哪）",
                 '示例：{"sub":"apk-sign","path":"mod.apk","out":"signed.apk"}'),
    "apk-diff": ("other", "apk-diff 需要 params.other（另一个 APK 路径）",
                 '示例：{"sub":"apk-diff","path":"a.apk","other":"b.apk"}'),
    "apk-arsc-patch": ("key", "apk-arsc-patch 需要 params.key（要改哪个资源，如 string/app_name）",
                       '示例：{"sub":"apk-arsc-patch","path":"app.apk","out":"mod.apk",'
                       '"key":"string/app_name","value":"新名字"}'),
    "apk-arsc-set": ("key", "apk-arsc-set 需要 params.key（type/key）与 params.value",
                     '示例：{"sub":"apk-arsc-set","path":"app.apk","out":"mod.apk",'
                     '"key":"color/accent","value":"#FF3366","kind":"color"}'),
    "apk-arsc-add": ("value", "apk-arsc-add 需要 params.value（新字符串的值）",
                     '示例：{"sub":"apk-arsc-add","path":"app.apk","out":"mod.apk",'
                     '"value":"我的新文案","name":"custom_label"}'),
    "apk-arsc-remove": ("key", "apk-arsc-remove 需要 params.key（要置空的 type/key）",
                        '示例：{"sub":"apk-arsc-remove","path":"app.apk","out":"mod.apk",'
                        '"key":"string/old_label"}'),
    "apk-dex-find": ("query", "apk-dex-find 需要 params.query（类名/方法名片段）",
                     '示例：{"sub":"apk-dex-find","path":"app.apk","query":"MainActivity"}'),
    "apk-dex-methods": ("class", "apk-dex-methods 需要 params.class（类名或片段）",
                        '示例：{"sub":"apk-dex-methods","path":"app.apk","class":"MainActivity"}'),
    "apk-dex-refs": ("query", "apk-dex-refs 需要 params.query（要找的字符串片段，如某个 URL）",
                     '示例：{"sub":"apk-dex-refs","path":"app.apk","query":"127.0.0.1"}'),
    "apk-dex-callers": ("symbol", "apk-dex-callers 需要 params.symbol（被调用的方法名或 类;->方法）",
                        '示例：{"sub":"apk-dex-callers","path":"app.apk","symbol":"setContentView"}'),
}

#: 除 `key` 之外还需要「值」的子命令（缺 value 要在读盘之前报，否则只会看到「文件不存在」）
APK_EXTRA_REQUIRED: dict[str, tuple[str, str, str]] = {
    "apk-arsc-patch": ("value", "apk-arsc-patch 需要 params.value（新的字符串值）",
                       '示例：{"sub":"apk-arsc-patch","key":"string/app_name",'
                       '"value":"新名字","out":"mod.apk"}'),
}


#: 取 dex 字节（.dex 文件直接读；.apk 里读 classes*.dex 条目）
def _dex_blobs(path: Path, dex_name: str = "") -> tuple[list[tuple[str, bytes]], str]:
    if path.suffix.lower() == ".dex":
        try:
            return [(path.name, path.read_bytes())], ""
        except OSError as exc:
            return [], str(exc)
    try:
        with zipfile.ZipFile(path) as archive:
            names = [
                name for name in archive.namelist()
                if re.fullmatch(r"classes\d*\.dex", name.rsplit("/", 1)[-1])
            ]
            if dex_name:
                names = [name for name in names if name == dex_name or name.endswith("/" + dex_name)]
            return [(name, archive.read(name)) for name in sorted(names)], ""
    except (OSError, zipfile.BadZipFile) as exc:
        return [], f"{type(exc).__name__}: {exc}"


def _act_apk(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """APK/安卓二进制包操作（`dah/apk/`）：解清单、列条目、读文件、替换、重打包、签名、校验、比对。

    为什么挂在 decode 下：decode 本来就是「解包/编码识别/二进制取证」，而 APK 是 zip +
    二进制 XML + 签名块；挂这里不新增 action，常驻 schema 一个 token 都不涨。
    """
    try:
        from .apk import ops as apk
    except ImportError as exc:  # noqa: BLE001 - 缺模块要诚实报，不能假装能解
        return _payload(False, f"APK 能力不可用（{exc}）",
                        next_="确认 dah/apk/ 目录存在（zip/axml/sign/ops 四个模块）")

    path = _apk_path(params, task)
    if path is None:
        return _payload(
            False,
            "APK 操作需要文件路径（params.path）",
            key=[f"sub 取：{'/'.join(APK_SUBS)}"],
            next_='示例：{"action":"decode","params":{"sub":"apk","path":"app.apk"}}',
        )
    # 缺参先于读盘报错：模型拿到的应该是"少给什么"，而不是"文件不存在"
    for table in (APK_REQUIRED, APK_EXTRA_REQUIRED):
        requirement = table.get(sub)
        if requirement is None:
            continue
        field, message, example = requirement
        value = params.get(field)
        if value in (None, "", {}, []):
            return _payload(False, message, next_=example,
                            key=[f"sub 取：{'/'.join(APK_SUBS)}"])
    if not path.exists():
        return _payload(False, f"文件不存在：{util.pretty_path(str(path))}",
                        next_="确认路径；相对路径按 workspace 或当前目录解析",
                        key=[f"当前目录：{Path.cwd()}"])
    src = str(path)
    # 上限从 40 提到 500：实测 apk-dex-insns 一个方法有 66 条指令、dex-find 有 37 个类，
    # 原来 40 的上限会把「用户明确要求看全部」也夹住，导致结论依然是截断值。
    # 输出体积仍由 _fit_text / budget_tokens 裁剪兜底，不会因此爆 token。
    limit = full._as_int(params.get("limit"), 8, minimum=1, maximum=500)

    def wrap(result: dict[str, Any], extra_key: list[str] | None = None) -> dict[str, Any]:
        ok = bool(result.get("ok"))
        key = list(extra_key or [])
        return _payload(
            ok, str(result.get("summary") or ("完成" if ok else "失败")),
            key=key,
            evidence=[f"文件 {util.pretty_path(src)}（{_decode_size(path.stat().st_size)}）"],
            next_=str(result.get("next") or ""),
            data=result.get("data"),
        )

    # ---- 解 AndroidManifest ----
    if sub == "apk":
        result = apk.manifest(src)
        data = result.get("data") or {}
        key: list[str] = []
        if data:
            perms = [str(p).rsplit(".", 1)[-1] for p in (data.get("permissions") or [])]
            comps = data.get("components") or {}
            key = [
                f"包名 {data.get('package')} · 版本 {data.get('version_name')}({data.get('version_code')})",
                f"minSdk {data.get('min_sdk')} · targetSdk {data.get('target_sdk')}"
                f" · 编译态 {data.get('compiled')}",
                f"权限 {data.get('permissions_count')} 个：{', '.join(perms[:10]) or '—'}",
                f"组件 {data.get('components_count')} 个：{json.dumps(comps, ensure_ascii=False)[:160]}",
            ]
            if data.get("application_label"):
                key.append(f"label={data.get('application_label')} icon={data.get('application_icon')}")
        return wrap(result, key)

    # ---- 列条目 ----
    if sub == "apk-list":
        result = apk.list_entries(src, pattern=full._as_text(params.get("pattern")),
                                 limit=limit)
        data = result.get("data") or {}
        rows = data.get("entries") or []
        key = [f"{row.get('name')}  {_decode_size(int(row.get('file_size') or 0))}"
               for row in rows[:limit]]
        if data.get("total") and data.get("total") != len(rows):
            key.append(f"…共 {data.get('total')} 条（limit={limit}；用 pattern 过滤）")
        return wrap(result, key)

    # ---- 读单个条目 ----
    if sub == "apk-read":
        name = full._as_text(params.get("name")) or full._as_text(params.get("entry"))
        if not name:
            return _payload(False, "apk-read 需要 params.name（要读哪个条目）",
                            next_='示例：{"sub":"apk-read","path":"app.apk","name":"AndroidManifest.xml"}')
        result = apk.read_entry(src, name)
        data = result.get("data") or {}
        text = _apk_entry_text(data)
        key = [f"kind={data.get('kind')} · {_decode_size(int(data.get('file_size') or 0))}"
               f" · crc={data.get('crc')}"]
        key.extend(_clip(line, 200) for line in text.splitlines()[:limit] if line.strip())
        return wrap(result, key)

    # ---- 解出条目到目录 ----
    if sub == "apk-extract":
        out = full._as_text(params.get("out")) or full._as_text(params.get("out_dir"))
        if not out:
            return _payload(False, "apk-extract 需要 params.out（解到哪个目录）",
                            next_='示例：{"sub":"apk-extract","path":"app.apk","out":"data/apk_out"}')
        names = params.get("names") or []
        if isinstance(names, str):
            names = [item.strip() for item in names.split(",") if item.strip()]
        result = apk.extract(src, out, names=[str(item) for item in names] or None,
                             pattern=full._as_text(params.get("pattern")), limit=limit * 25)
        data = result.get("data") or {}
        written = data.get("written") or data.get("files") or []
        key = [f"已写出 {len(written)} 个文件到 {util.pretty_path(out)}"]
        for item in written[:limit]:
            if isinstance(item, dict):
                size = item.get("bytes") or item.get("size") or 0
                key.append(f"{item.get('name')}  {_decode_size(int(size))}"
                           f"  → {util.pretty_path(str(item.get('path') or ''))}")
            else:
                key.append(str(item))
        return wrap(result, key)

    # ---- 替换条目内容（文本会自动编码成二进制 XML）----
    if sub == "apk-replace":
        out = full._as_text(params.get("out"))
        changes = params.get("changes")
        if not isinstance(changes, dict) or not changes:
            return _payload(
                False, "apk-replace 需要 params.changes（{条目名: 新内容}）",
                next_='示例：{"sub":"apk-replace","path":"app.apk","out":"mod.apk",'
                      '"changes":{"assets/x.json":"{\\"a\\":1}"}}')
        if not out:
            return _payload(False, "apk-replace 需要 params.out（输出文件）",
                            next_="给一个不覆盖原包的输出路径")
        result = apk.replace_files(
            src, out, {str(k): v for k, v in changes.items()},
            strip_sig=full._as_bool(params.get("strip_sig"), True),
            align=full._as_bool(params.get("align"), True),
        )
        data = result.get("data") or {}
        written = data.get("bytes") or data.get("size") or 0
        key = [f"已写 {util.pretty_path(str(out))}"
               + (f"（{_decode_size(int(written))}）" if written else ""),
               f"改动条目：{', '.join(str(item) for item in (data.get('changed') or list(changes))[:limit])}"]
        if data.get("removed_signature"):
            key.append("已移除旧签名（改包必须重签才能安装）：用 sub=apk-sign 重新签")
        return wrap(result, key)

    # ---- 重打包 ----
    if sub == "apk-repack":
        out = full._as_text(params.get("out"))
        if not out:
            return _payload(False, "apk-repack 需要 params.out（输出文件）",
                            next_="给输出路径；要装回手机还得 sub=apk-sign")
        result = apk.repack(
            src, out,
            strip_sig=full._as_bool(params.get("strip_sig"), False),
            align=full._as_bool(params.get("align"), False),
        )
        data = result.get("data") or {}
        written = data.get("bytes") or data.get("size") or 0
        key = [f"已写 {util.pretty_path(str(out))}"
               + (f"（{_decode_size(int(written))}）" if written else "")]
        if data.get("identical") is not None:
            key.append(f"与原包字节一致：{data.get('identical')}"
                       + (f"（CRC 一致 {data.get('crc_match')}）" if data.get("crc_match") else ""))
        return wrap(result, key)

    # ---- 签名 ----
    if sub == "apk-sign":
        out = full._as_text(params.get("out"))
        if not out:
            return _payload(False, "apk-sign 需要 params.out（签好写到哪）",
                            next_="给输出路径；首次会自动生成密钥（params.generate=true）")
        result = apk.sign_apk(
            src, out,
            key_path=full._as_text(params.get("key")) or None,
            key_password=full._as_text(params.get("key_password")) or None,
            generate=full._as_bool(params.get("generate"), True),
        )
        data = result.get("data") or {}
        written = data.get("bytes") or data.get("size") or 0
        key = [f"已写 {util.pretty_path(str(out))}"
               + (f"（{_decode_size(int(written))}）" if written else "")]
        v1, v2 = data.get("v1"), data.get("v2")
        if v1 is not None or v2 is not None:
            key.append(f"签名方案：v1={v1} v2={v2}")
        if data.get("aligned"):
            key.append(f"已按页对齐（{data.get('page')} 字节）")
        subject = data.get("key_subject") or (data.get("key") or {}).get("subject")
        if subject:
            key.append(f"证书：{subject}")
        if data.get("self_signed"):
            key.append("自签名证书 ≠ 受信任 CA；装手机提示未知来源属正常")
        return wrap(result, key)

    # ---- 校验签名 ----
    if sub == "apk-verify":
        result = apk.verify_apk(src)
        data = result.get("data") or {}
        key = []
        v1 = data.get("v1") or {}
        if v1:
            if not v1.get("present"):
                key.append("v1：未签名")
            else:
                bits = [f"ok={v1.get('ok')}"]
                if v1.get("entries_checked") is not None:
                    bits.append(f"校验 {v1.get('entries_checked')} 条目")
                if v1.get("entries_missing"):
                    bits.append(f"缺 {v1.get('entries_missing')} 条")
                if v1.get("pkcs7_ok") is not None:
                    bits.append(f"PKCS#7 {'通过' if v1.get('pkcs7_ok') else '失败'}")
                if v1.get("pkcs7_signer"):
                    bits.append(str(v1.get("pkcs7_signer"))
                                + ("（自签名）" if v1.get("self_signed") else ""))
                if v1.get("reason"):
                    bits.append(f"原因：{v1.get('reason')}")
                key.append("v1：" + " · ".join(bits))
        v2 = data.get("v2") or {}
        if v2:
            if not v2.get("present"):
                key.append("v2：无签名块")
            else:
                bits = [f"ok={v2.get('ok')}", str(v2.get("algorithm") or "")]
                if v2.get("reason"):
                    bits.append(f"原因：{v2.get('reason')}")
                signers = v2.get("signers") or []
                if signers and isinstance(signers[0], dict):
                    bits.append(f"digest_ok={signers[0].get('digest_ok')}"
                                f"/sig_ok={signers[0].get('signature_ok')}")
                key.append("v2：" + " · ".join(bit for bit in bits if bit))
        block = data.get("signing_block") or {}
        if block.get("present"):
            schemes = [str(item) for item in (block.get("schemes") or [])]
            line = "签名块：块内 scheme = " + ("/".join(schemes) if schemes else "无")
            if any(item.startswith("v3") for item in schemes) and "v2" in schemes:
                line += "（只签 v1+v2，重签后 v3 会丢）"
            key.append(line)
        elif v2.get("present") or v1.get("present"):
            key.append("签名块：无 APK Signing Block（纯 v1 签名）")
        return wrap(result, key)

    # ---- 比对两个包 ----
    if sub == "apk-diff":
        other = full._as_text(params.get("other")) or full._as_text(params.get("right"))
        if not other:
            return _payload(False, "apk-diff 需要 params.other（另一个 APK 路径）",
                            next_='示例：{"sub":"apk-diff","path":"a.apk","other":"b.apk"}')
        result = apk.diff(src, other)
        data = result.get("data") or {}
        key = []
        for field, label in (("added", "新增"), ("removed", "删除"), ("changed", "改动")):
            items = data.get(field) or []
            if items:
                key.append(f"{label} {len(items)}：{', '.join(str(i) for i in items[:limit])}")
        if not key:
            key = ["两个包的条目与内容完全一致"]
        return wrap(result, key)

    # ---- 资源表：看摘要 / 搜条目 / 改字符串值 ----
    if sub == "apk-arsc":
        result = apk.arsc_summary(src)
        data = result.get("data") or {}
        key = list(data.get("summary_lines") or [])
        if data.get("by_type"):
            key.append("类型分布：" + "、".join(f"{k}×{v}" for k, v in data["by_type"].items()))
        if data.get("strings"):
            key.append("字符串池：" + "、".join(f"#{i} {name!r}"
                                              for i, name in enumerate(data["strings"][:8])))
        return wrap(result, key)

    if sub == "apk-arsc-find":
        result = apk.arsc_find(
            src,
            full._as_text(params.get("query")) or full._as_text(params.get("key")),
            type_=full._as_text(params.get("type")),
            limit=limit,
        )
        key = []
        for item in (result.get("data") or {}).get("results") or []:
            key.append(f"{item.get('res_id')} {item.get('name')} [{item.get('config')}] "
                       f"= {str(item.get('value'))[:60]}")
        return wrap(result, key)

    if sub == "apk-arsc-patch":
        out = full._as_text(params.get("out"))
        entry = full._as_text(params.get("key")) or full._as_text(params.get("name"))
        value = params.get("value")
        if not out:
            return _payload(False, "apk-arsc-patch 需要 params.out（改完写到哪）",
                            next_="给一个不覆盖原包的输出路径；改完还要 sub=apk-sign")
        if value is None:
            return _payload(False, "apk-arsc-patch 需要 params.value（新的字符串值）",
                            next_='示例：{"sub":"apk-arsc-patch","key":"string/app_name",'
                                  '"value":"新名字","out":"mod.apk"}')
        result = apk.arsc_patch(src, out, str(entry), str(value))
        data = result.get("data") or {}
        key = []
        if data.get("description"):
            key.append(str(data["description"]))
        shared = data.get("shared") or []
        if shared:
            key.append(f"共享该字符串的条目（{len(shared)}）：{', '.join(str(s) for s in shared[:6])}")
        if data.get("size"):
            key.append(f"输出 {util.pretty_path(str(out))}（{_decode_size(int(data['size']))}）")
        return wrap(result, key)

    # ---- v1.3：资源值按类型改写 / 新增条目 / 置空条目（实现在 dah/apk/arsc.py 的写路径） ----
    if sub in ("apk-arsc-set", "apk-arsc-add", "apk-arsc-remove"):
        out = full._as_text(params.get("out"))
        if not out:
            return _payload(False, f"{sub} 需要 params.out（改完写到哪）",
                            next_="给一个不覆盖原包的输出路径；改完还要 sub=apk-sign")
        dry_run = full._as_bool(params.get("dry_run"), False)
        if sub == "apk-arsc-set":
            result = apk.arsc_set(
                src, out,
                str(full._as_text(params.get("key")) or ""),
                params.get("value"),
                kind=full._as_text(params.get("kind")) or "",
                dry_run=dry_run,
            )
        elif sub == "apk-arsc-add":
            result = apk.arsc_add(
                src, out, params.get("value"),
                name=full._as_text(params.get("name")) or "",
                dry_run=dry_run,
            )
        else:
            result = apk.arsc_remove(
                src, out, str(full._as_text(params.get("key")) or ""), dry_run=dry_run)
        data = result.get("data") or {}
        key = []
        changed = data.get("changed") or []
        if changed:
            key.append("改动 " + "、".join(str(item) for item in changed[:6]))
        if data.get("note"):
            key.append(_clip(str(data["note"]), 160))
        if data.get("size"):
            key.append(f"输出 {util.pretty_path(str(out))}（{_decode_size(int(data['size']))}）")
        return wrap(result, key)

    if sub == "apk-dex":
        result = apk.dex_summary(src, dex_name=full._as_text(params.get("dex")))
        data = result.get("data") or {}
        key = []
        for item in (data.get("dexes") or [])[:4]:
            if not item.get("ok"):
                key.append(f"{item.get('dex')}: 解析失败 {item.get('error')}")
                continue
            key.append(f"{item.get('dex')}：v{item.get('version')} · {item.get('classes')} 类 · "
                       f"{item.get('methods')} method_id · {item.get('strings')} 字符串 · "
                       f"{item.get('size')} 字节")
            names = item.get("class_names") or []
            if names:
                key.append("  类名样例：" + "、".join(names[:6]))
        return wrap(result, key)

    if sub == "apk-dex-find":
        query = full._as_text(params.get("query")) or full._as_text(params.get("class")) \
            or str(task or "").strip()
        if not query:
            return _payload(False, "apk-dex-find 需要 params.query（类名/方法名片段）",
                            next_='示例：{"sub":"apk-dex-find","path":"app.apk","query":"MainActivity"}')
        # 这里不能沿用共享的 limit（默认 8 / 上限 40）：实测查 "Folia" 真值 37 个类，
        # 用共享 limit 会报「命中 8 个类」——把「前 8 条」当成总数，属假结果。
        find_limit = full._as_int(params.get("limit"), 40, minimum=1, maximum=200)
        result = apk.dex_find(src, query, dex_name=full._as_text(params.get("dex")),
                              limit=find_limit)
        data = result.get("data") or {}
        key = []
        if data.get("truncated"):
            key.append(f"⚠️ 已截断：只显示前 {find_limit} 个类，总数更多（加大 limit）")
        for item in data.get("results") or []:
            methods = item.get("methods") or []
            key.append(f"{item.get('class')}  [{item.get('dex')}]  "
                       f"super={item.get('superclass') or '—'}  方法 {len(methods)}")
            for method in methods[:4]:
                key.append(f"    {method.get('name')}{method.get('signature')}")
        return wrap(result, key)

    if sub == "apk-dex-methods":
        query = full._as_text(params.get("class")) or full._as_text(params.get("query")) \
            or str(task or "").strip()
        if not query:
            return _payload(False, "apk-dex-methods 需要 params.class（类名或片段）",
                            next_='示例：{"sub":"apk-dex-methods","path":"app.apk","class":"MainActivity"}')
        result = apk.dex_methods(src, query, dex_name=full._as_text(params.get("dex")),
                                 limit=full._as_int(params.get("limit"), 40, minimum=1, maximum=200))
        data = result.get("data") or {}
        key = []
        for cls in (data.get("classes") or [])[:2]:
            key.append(f"{cls.get('class')}  super={cls.get('superclass') or '—'}  "
                       f"[{cls.get('dex')}]")
            for method in (cls.get("methods") or [])[:limit]:
                code = f" code=0x{method.get('code_off'):x}" if method.get("code_off") else ""
                insns = f" insns={method.get('insns_size')}" if method.get("insns_size") else ""
                key.append(f"  {method.get('access') or '—'} {method.get('name')}"
                           f"{method.get('signature')}{code}{insns}")
            for field in (cls.get("fields") or [])[:6]:
                key.append(f"  字段 {field.get('access') or '—'} {field.get('name')}: "
                           f"{field.get('type')}")
        return wrap(result, key)

    # ---- apk-dex-refs / apk-dex-callers / apk-dex-insns：dex 交叉引用（v1.3） ----
    if sub in ("apk-dex-refs", "apk-dex-callers", "apk-dex-insns"):
        from .apk import dex as dexmod

        if sub == "apk-dex-insns" and not (params.get("class") and params.get("method")):
            return _payload(
                False,
                "apk-dex-insns 需要 params.class 与 params.method",
                next_='示例：{"sub":"apk-dex-insns","path":"app.apk","class":"MainActivity","method":"onCreate"}',
            )
        blobs, problem = _dex_blobs(path, full._as_text(params.get("dex")) or "")
        if problem:
            return _payload(False, f"读取 dex 失败：{problem}", next_="确认路径是 APK 或 .dex 文件")
        if not blobs:
            return _payload(False, "没有找到 classes*.dex", next_="先用 sub=apk-list 看包内条目")
        rows: list[dict[str, Any]] = []
        notes: list[str] = []
        truncated = False
        for dex_name, blob in blobs:
            if sub == "apk-dex-refs":
                got = dexmod.find_string_refs(blob, str(params.get("query") or ""), limit=limit)
                rows.extend({**item, "dex": dex_name} for item in (got.get("refs") or []))
            elif sub == "apk-dex-callers":
                got = dexmod.find_callers(blob, str(params.get("symbol") or ""), limit=limit)
                rows.extend({**item, "dex": dex_name} for item in (got.get("callers") or []))
            else:
                got = dexmod.method_insns(
                    blob, str(params.get("class") or ""), str(params.get("method") or ""))
                if got.get("ok"):
                    rows.extend({**item, "dex": dex_name} for item in (got.get("insns") or []))
                    notes.append(
                        f"{dex_name}: {got.get('signature')} code_off=0x{int(got.get('code_off') or 0):x} "
                        f"{got.get('insns_size')} units"
                    )
                elif got.get("note"):
                    notes.append(f"{dex_name}: {got.get('note')}")
            # 底层 find_* 会置 truncated；不汇总就会把「前 limit 条」当成总数报给用户
            # （实测 apk-dex-callers 报「8 条」而真值 20、apk-dex-find 报「命中 8 个类」而真值 37）。
            truncated = truncated or bool(got.get("truncated"))
            if len(rows) >= limit:
                truncated = True
                break
        key = [
            f"{note}" for note in notes[:2]
        ]
        if sub == "apk-dex-refs":
            for item in rows[:limit]:
                key.append(
                    f"{item.get('class')}::{item.get('method')} @insn{item.get('insn_offset')} "
                    f"→ {_clip(str(item.get('string')), 80)}"
                )
        elif sub == "apk-dex-callers":
            for item in rows[:limit]:
                key.append(
                    f"{item.get('caller_class')}::{item.get('caller_method')} "
                    f"@insn{item.get('insn_offset')} ({item.get('mnemonic')})"
                )
        else:
            for item in rows[: limit]:
                target = str(item.get("target") or "")
                key.append(
                    f"+{item.get('insn_offset')} {item.get('mnemonic')}"
                    + (f" {target}" if target else "")
                )
        label = {"apk-dex-refs": "引用", "apk-dex-callers": "调用点", "apk-dex-insns": "指令"}[sub]
        shown = len(rows[:limit])
        summary = f"{'≥' if truncated else ''}{shown} 条{label}"
        if truncated:
            summary += "（已截断，加大 limit 看全部）"
        # data 必须带 items，否则 log JSON 的 data 恒为 {}，程序化消费方拿不到明细
        return wrap(
            {"ok": True, "summary": summary, "data": {"items": rows, "notes": notes,
                                                      "truncated": truncated}},
            key,
        )

    return _payload(False, f"apk 未实现 sub={sub}", key=[f"可用：{'/'.join(APK_SUBS)}"])


#: ELF 子命令（安卓 .so）。同样挂在 decode 下：改 libil2cpp.so 这类原生库要的是
#: 「VA 到底对应文件哪个偏移」，而这正是 decode（二进制取证）的主场，顺带不占常驻 schema。
ELF_SUBS: tuple[str, ...] = (
    "elf", "elf-sections", "elf-symbols", "elf-va", "elf-func", "elf-patch",
    "elf-reloc", "elf-reloc-at", "elf-reloc-sym",
)

#: ELF 子命令的必需参数（同样先校验参数再读盘）
ELF_REQUIRED: dict[str, tuple[str, str, str]] = {
    "elf-va": ("addr", "elf-va 需要 params.addr（要换算的地址或符号名，如 0x8a1c40）",
               '示例：{"sub":"elf-va","path":"libil2cpp.so","addr":"0x8a1c40","mode":"va"}'),
    "elf-func": ("symbol", "elf-func 需要 params.symbol（函数名，可给片段）",
                 '示例：{"sub":"elf-func","path":"libil2cpp.so","symbol":"il2cpp_init"}'),
    "elf-patch": ("hex", "elf-patch 需要 params.hex（写入的十六进制字节，如 c0035fd6）",
                  '示例：{"sub":"elf-patch","path":"libil2cpp.so","symbol":"xxx","hex":"c0035fd6"}'),
    "elf-reloc-at": ("addr", "elf-reloc-at 需要 params.addr（要查的地址，如 0x8a1c40）",
                     '示例：{"sub":"elf-reloc-at","path":"lib.so","addr":"0x8a1c40"}'),
    "elf-reloc-sym": ("symbol", "elf-reloc-sym 需要 params.symbol（导入符号名，如 memcpy）",
                      '示例：{"sub":"elf-reloc-sym","path":"lib.so","symbol":"memcpy"}'),
}


def _pairs(value: Any) -> list[tuple[str, int]]:
    """把「{名: 数}」或「[{'type'/'name':.., 'count':..}]」统一成 (名, 数) 列表。

    ELF 那个模块的统计字段两种形状都出现过（dict 与 list），接线层不该为形状差异崩。
    """
    if isinstance(value, dict):
        out: list[tuple[str, int]] = []
        for name, num in value.items():
            try:
                out.append((str(name), int(num)))
            except (TypeError, ValueError):
                continue
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if not isinstance(item, dict):
                continue
            name = str(item.get("type") or item.get("name") or item.get("key") or "")
            try:
                num = int(item.get("count") or item.get("num") or item.get("n") or 0)
            except (TypeError, ValueError):
                num = 0
            if name:
                out.append((name, num))
        return out
    return []


def _act_elf(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """ELF/安卓 .so 解析：段表、符号、VA↔文件偏移换算、函数字节区间、dry-run hex patch。

    解决的实际问题：手改 libil2cpp.so 时到处硬编码 `off = va - 0x4000`，段一变就全错。
    这里直接按 PT_LOAD 段表给出 bias（= p_vaddr - p_offset），并明写落在哪个段哪个节。
    """
    try:
        from .apk import elf as elfmod
    except ImportError as exc:  # noqa: BLE001 - 缺模块要诚实报
        return _payload(False, f"ELF 解析不可用（{exc}）", next_="确认 dah/apk/elf.py 存在")

    path = _apk_path(params, task)
    if path is None:
        return _payload(
            False,
            "ELF 操作需要文件路径（params.path）",
            key=[f"sub 取：{'/'.join(ELF_SUBS)}"],
            next_='示例：{"action":"decode","params":{"sub":"elf","path":"lib/arm64-v8a/libil2cpp.so"}}',
        )
    requirement = ELF_REQUIRED.get(sub)
    if requirement is not None:
        field, message, example = requirement
        if params.get(field) in (None, "", {}, []):
            return _payload(False, message, next_=example, key=[f"sub 取：{'/'.join(ELF_SUBS)}"])
    if not path.exists():
        return _payload(
            False,
            f"文件不存在：{util.pretty_path(str(path))}",
            next_="APK 里的 .so 先用 sub=apk-extract 解出来，再对解出的文件跑 elf",
        )
    src = str(path)
    limit = full._as_int(params.get("limit"), 12, minimum=1, maximum=60)
    evidence = f"文件 {util.pretty_path(src)}（{_decode_size(path.stat().st_size)}）"

    def wrap(result: dict[str, Any], key: list[str]) -> dict[str, Any]:
        ok = bool(result.get("ok"))
        return _payload(
            ok,
            str(result.get("summary") or result.get("error") or ("完成" if ok else "失败")),
            key=key,
            evidence=[evidence],
            next_=str(result.get("note") or ""),
            data=result,
        )

    # ---- elf：概况 ----
    if sub == "elf":
        result = elfmod.info(src)
        if not result.get("ok"):
            return wrap(result, [])
        counts = result.get("counts") or {}
        loads = [item for item in (result.get("segments") or []) if str(item.get("type")) == "LOAD"]
        key = [
            f"{result.get('format')} · {result.get('machine')} · {result.get('type')} · 入口 0x{int(result.get('entry') or 0):x}",
            f"LOAD {len(loads)} 段 · 节 {counts.get('sections')} · 符号 {counts.get('symbols')} · .dynamic {counts.get('dynamic')}",
        ]
        if result.get("soname"):
            key.append(f"soname {result['soname']}")
        if result.get("needed"):
            key.append("依赖 " + ", ".join(str(item) for item in result["needed"][:6]))
        if result.get("known_sections"):
            key.append("关键节 " + ", ".join(str(item) for item in result["known_sections"][:8]))
        for item in loads[:4]:
            key.append(
                f"LOAD p_offset=0x{int(item.get('offset') or 0):x} p_vaddr=0x{int(item.get('vaddr') or 0):x} "
                f"filesz=0x{int(item.get('filesz') or 0):x} {item.get('flags') or ''} "
                f"bias=0x{int(item.get('bias') or 0):x}"
            )
        return wrap(
            {**result, "summary": f"{result.get('machine')} 的 {result.get('type')}，LOAD {len(loads)} 段"},
            key,
        )

    # ---- elf-sections：节表 ----
    if sub == "elf-sections":
        rows = elfmod.sections(src, full._as_text(params.get("filter")) or None)
        if isinstance(rows, dict):
            return wrap(rows, [])
        key = [
            f"{row.get('name')} type={row.get('type')} addr=0x{int(row.get('addr') or 0):x} "
            f"off=0x{int(row.get('offset') or 0):x} size=0x{int(row.get('size') or 0):x} {row.get('flags') or ''}"
            for row in rows[:limit]
        ]
        return wrap({"ok": True, "summary": f"{len(rows)} 个节", "sections": rows}, key)

    # ---- elf-symbols：符号表 ----
    if sub == "elf-symbols":
        filter_text = full._as_text(params.get("filter")) or None
        kind_text = full._as_text(params.get("kind")) or None
        # 多取一些再挑：.dynsym 开头是空符号和一串未定义导入（value=0），
        # 直接按前 N 条列出来全是 0x0，等于什么都没说。
        raw = elfmod.symbols(src, filter_text, kind_text, limit=max(limit * 6, 24))
        if isinstance(raw, dict):
            return wrap(raw, [])
        named = [row for row in raw if str(row.get("name") or "").strip()]
        # .dynsym 和 .symtab 会有同一符号的两份记录，去重后再排
        seen: set[tuple[str, int, int]] = set()
        unique: list[dict[str, Any]] = []
        for row in named:
            signature = (
                str(row.get("name") or ""),
                int(row.get("value") or 0),
                int(row.get("size") or 0),
            )
            if signature in seen:
                continue
            seen.add(signature)
            unique.append(row)
        defined = [row for row in unique if int(row.get("value") or 0) or int(row.get("size") or 0)]
        shown = (defined or unique)[:limit]
        key = []
        for row in shown:
            value = int(row.get("value") or 0)
            where = f"va=0x{value:x}" if value else "va=—（未定义/导入）"
            key.append(
                f"{row.get('name')} {where} size=0x{int(row.get('size') or 0):x} "
                f"{row.get('bind') or ''}/{row.get('type') or ''}"
            )
        summary = f"{len(raw)} 个符号（有名字 {len(named)}，已定义 {len(defined)}）"
        if filter_text or kind_text:
            summary += f"，按 filter={filter_text or '—'} kind={kind_text or '—'} 过滤"
        return wrap({"ok": True, "summary": summary, "symbols": shown}, key)

    # ---- elf-va：VA↔文件偏移（替代硬编码 bias） ----
    if sub == "elf-va":
        result = elfmod.resolve(src, params.get("addr"), full._as_text(params.get("mode")) or "va")
        if not result.get("ok"):
            return wrap(result, [])
        if result.get("mode") == "va":
            key = [
                f"VA 0x{int(result.get('va') or 0):x} → 文件偏移 0x{int(result.get('offset') or 0):x}",
                f"bias 0x{int(result.get('bias') or 0):x}（= p_vaddr - p_offset，同段内 offset = va - bias）",
            ]
        else:
            key = [
                f"文件偏移 0x{int(result.get('offset') or 0):x} → VA 0x{int(result.get('va') or 0):x}",
                f"bias 0x{int(result.get('bias') or 0):x}（= p_vaddr - p_offset，同段内 va = offset + bias）",
            ]
        if result.get("section"):
            key.append(f"落在节 {result.get('section')} · 段 #{result.get('segment_index')} 权限 {result.get('segment_flags') or '—'}")
        return wrap({**result, "summary": f"{result.get('input')} 换算完成"}, key)

    # ---- elf-func：函数字节区间 ----
    if sub == "elf-func":
        result = elfmod.read_func(src, str(params.get("symbol") or ""))
        if not result.get("ok"):
            return wrap(result, [])
        declared = int(result.get("size_declared") or 0)
        available = int(result.get("size_available") or 0)
        size_text = f"{declared} 字节" if declared else f"符号未标长度，给到前 {available} 字节"
        key = [
            f"{result.get('name')} va=0x{int(result.get('va') or 0):x} "
            f"文件偏移=0x{int(result.get('file_offset') or 0):x} · {size_text}",
            f"落在节 {result.get('section') or '—'} · 段 #{result.get('segment_index')}",
        ]
        preview = result.get("hex_preview")
        if preview:
            key.append(f"头部字节 {str(preview)[:96]}")
        return wrap({**result, "summary": "函数区间已定位（不反汇编）"}, key)

    # ---- elf-patch：改字节（默认 dry-run） ----
    if sub == "elf-patch":
        target = params.get("symbol") or params.get("addr") or params.get("target")
        if target in (None, "", [], {}):
            return _payload(
                False,
                "elf-patch 需要 params.symbol 或 params.addr（改哪里）",
                next_='示例：{"sub":"elf-patch","path":"libil2cpp.so","symbol":"xxx","hex":"c0035fd6"}；默认 dry_run=true，确认后加 "dry_run":false 才落盘',
            )
        result = elfmod.patch(src, target, params.get("hex"), full._as_bool(params.get("dry_run"), True))
        if not result.get("ok"):
            return wrap(result, [])
        key = [
            f"{result.get('target')} · 文件偏移 0x{int(result.get('file_offset') or 0):x} · "
            f"长度 {result.get('size')} · va=0x{int(result.get('va') or 0):x}",
            f"原字节 {str(result.get('old_preview') or result.get('old_hex') or '—')[:96]}",
            f"新字节 {str(result.get('new_preview') or result.get('new_hex') or params.get('hex'))[:96]}",
        ]
        key.append(
            "这是预览：没有写任何字节；确认后带 \"dry_run\":false 才落盘"
            if result.get("dry_run")
            else "已写入（改完记得重新签名 APK）"
        )
        return wrap({**result, "summary": "patch 预览" if result.get("dry_run") else "patch 已写入"}, key)

    # ---- elf-reloc：重定位表（谁在哪里被绑到哪） ----
    if sub == "elf-reloc":
        result = elfmod.relocations(src, kind=full._as_text(params.get("kind")) or None, limit=limit)
        if not result.get("ok"):
            return wrap(result, [])
        rows = result.get("relocations") or []
        key = [
            f"共 {result.get('total')} 条，匹配 {result.get('matched')}，显示 {result.get('shown')}"
            + ("（已截断，加大 limit）" if result.get("truncated") else ""),
        ]
        kinds = result.get("kinds") or {}
        if kinds:
            pairs = _pairs(kinds)
            key.append("结构类型 " + "、".join(f"{name}×{num}" for name, num in pairs[:4]))
        summary = elfmod.reloc_summary(src)
        if summary.get("ok"):
            top = sorted(_pairs(summary.get("by_type") or {}), key=lambda pair: -pair[1])[:4]
            if top:
                key.append("类型 top " + "、".join(f"{name}×{num}" for name, num in top))
            key.append(
                f"PLT {'有' if summary.get('has_plt') else '无'}"
                f"（{summary.get('plt_total')} 条）· 未映射 {summary.get('unmapped')}"
                f" · RELATIVE {summary.get('dynamic_relative_count')}"
            )
        for row in rows[:limit]:
            sym = str(row.get("symbol") or "")
            addend = int(row.get("addend") or 0)
            key.append(
                f"{row.get('type')} @va=0x{int(row.get('offset_va') or 0):x}"
                f"(off=0x{int(row.get('file_offset') or 0):x})"
                + (f" → {sym}" if sym else "")
                + (f"+0x{addend:x}" if addend else "")
                + f" [{row.get('section') or '?'}]"
            )
        return wrap({"ok": True, "summary": f"{result.get('matched')} 条重定位",
                     **result, "reloc_summary": summary}, key)

    # ---- elf-reloc-at：某个地址上压着什么重定位 ----
    if sub == "elf-reloc-at":
        result = elfmod.reloc_at(src, params.get("addr"))
        if not result.get("ok"):
            return wrap(result, [])
        reloc = result.get("reloc")
        key = []
        if reloc:
            key.append(
                f"{reloc.get('type')} @va=0x{int(reloc.get('offset_va') or 0):x}"
                f"(off=0x{int(reloc.get('file_offset') or 0):x})"
                + (f" → {reloc.get('symbol')}" if reloc.get("symbol") else "（无符号）")
                + (f"+0x{int(reloc.get('addend') or 0):x}" if reloc.get("addend") else "")
            )
            if reloc.get("section"):
                key.append(f"落在节 {reloc['section']} · 段 #{reloc.get('segment')}")
        elif result.get("near"):
            key.append(f"附近最近的重定位 {result.get('near')}")
        return wrap({**result, "summary": "该地址有重定位" if reloc else "该地址没有重定位"}, key)

    # ---- elf-reloc-sym：某导入符号在哪些位置被引用 ----
    if sub == "elf-reloc-sym":
        result = elfmod.reloc_targets(src, str(params.get("symbol") or ""), limit=limit)
        if not result.get("ok"):
            return wrap(result, [])
        rows = result.get("targets") or result.get("relocations") or []
        key = [
            f"@va=0x{int(row.get('offset_va') or 0):x} {row.get('type')} [{row.get('section') or '?'}]"
            for row in rows[:limit]
        ]
        return wrap({"ok": True, "summary": f"{len(rows)} 处引用 {params.get('symbol')}",
                     **result}, key)

    return _payload(False, f"elf 未实现 sub={sub}", key=[f"可用：{'/'.join(ELF_SUBS)}"])


def _act_decode(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    sub = (full._as_text(params.get("sub")) or "auto").lower()
    if sub in APK_SUBS:
        return _act_apk(sub, task, params, budget)
    if sub in ELF_SUBS:
        return _act_elf(sub, task, params, budget)
    try:
        from . import forensic as fx
    except ImportError as exc:
        return _payload(
            False,
            f"解包/解码能力不可用（{exc}）",
            next_="检查 dah/forensic.py 是否存在；编码识别可先用 action=research 查规则",
        )

    sub = (full._as_text(params.get("sub")) or "auto").lower()
    if sub not in DECODE_SUBS:
        return _payload(
            False,
            f"decode 不支持 sub={sub}",
            key=[f"sub 取：{'/'.join(DECODE_SUBS)}"],
            next_="按列表选 sub；不确定用 sub=auto",
        )
    limit = full._as_int(params.get("limit"), 6, minimum=1, maximum=30)

    if sub == "technique":
        return _decode_technique(task, params, fx, limit)

    # ---- auto：有文件先识别，有文本先自动解码 ----
    if sub == "auto":
        path = _decode_path(params)
        text_value = full._as_text(params.get("text")) or full._as_text(params.get("data"))
        looks_textish = bool(text_value) or bool(full._as_text(params.get("hex")))
        if path is not None and not looks_textish:
            data, label, error = _decode_bytes(params, task)
            if error:
                return _payload(False, error, next_="检查 path 是否写对；或直接传 params.text")
            info = fx.analyze_bytes(data, name=label)
            key = _decode_type_lines(info)
            if info.get("is_text") and len(data) <= 64 * 1024:
                auto = fx.decode_auto(data.decode("utf-8", "replace"))
                if auto.get("chain"):
                    key.append(f"自动解码：{'→'.join(auto.get('chain') or [])} → {_decode_preview(str(auto.get('text')), 160)}")
            payload = _payload(
                bool(info.get("ok")) and info.get("kind") != "unknown",
                f"文件识别：{info.get('kind')}（{info.get('desc')}）",
                key=key,
                evidence=[f"sha256={str(info.get('sha256'))[:16]}…", f"大小 {_decode_size(int(info.get('size') or 0))}"],
                next_=(info.get("next") or ["按类型选 sub：archive/bin/png/pdf/pyc/strings"])[0],
                data=info,
            )
            if info.get("kind") != "unknown":
                _decode_capture(payload, task=task, params=params, note=f"识别文件类型 {info.get('kind')}")
            return payload
        if not looks_textish and path is None:
            # 模型常把密文直接放进 task（只传 task 自动路由），所以这里用 task 兜底；
            # 兜底后如果解不出链、且这句是人话（含中文），再明确引导去 params.text。
            raw_task = str(task or "").strip()
            if not raw_task:
                return _payload(
                    False,
                    "auto 需要 params.path（文件）或 params.text/hex（文本）",
                    next_="示例：{\"sub\":\"auto\",\"text\":\"SGVsbG8=\"}；文件：{\"sub\":\"auto\",\"path\":\"a.zip\"}",
                )
            text_value = raw_task
            looks_textish = True
        text, label, note = _decode_text(params, task)
        if note and not text:
            return _payload(False, note, next_="改用 params.path 传文件")
        result = fx.decode_auto(text)
        chain = list(result.get("chain") or [])
        if label == "task" and not chain and _has_cjk(text):
            return _payload(
                False,
                f"这句话里没找到可解码内容（{_clip(text, 40)}）",
                key=["decode 需要密文本身：base64/hex/摩斯/URL 编码串，或压缩包/二进制文件路径"],
                next_="把密文放进 params.text（或 hex 参数），文件用 params.path；先用 sub=detect 看类型也行",
            )
        recovered = str(result.get("text") or "")
        ok = bool(result.get("ok"))
        key = []
        if recovered:
            key.append(f"结果：{_decode_preview(recovered, 300)}")
        if chain:
            key.append(f"解码链：{' → '.join(chain)}（{len(chain)} 层）")
        scores = list(result.get("layer_scores") or [])
        if scores:
            key.append("逐层可读性：" + " → ".join(str(score) for score in scores))
        if result.get("tried"):
            key.append("尝试过：" + "、".join(str(item) for item in (result.get("tried") or [])[:10]))
        if note:
            key.append(note)
        payload = _payload(
            ok,
            f"自动解码{'成功' if ok else '未成功'}：{'→'.join(chain) if chain else '原文已是可读文本'}"
            f"（评分 {result.get('score')}，停止原因 {result.get('stop')}）",
            key=key,
            evidence=[f"输入 {label}，{len(text)} 字符；成功判据 可读性评分 ≥60"],
            next_="解出的内容可直接用；要继续拆（比如里面是另一个压缩包）把结果再传给 sub=auto"
            if ok
            else "换方向：sub=decode codec=caesar / sub=xor / sub=strings 看可打印串",
            data=result,
        )
        if ok and chain:
            _decode_capture(payload, task=task, params=params, note=f"解码链 {'→'.join(chain)}")
        return payload

    # ---- 以下 sub 都需要字节/文本输入 ----
    if sub == "decode":
        text, label, note = _decode_text(params, task)
        if not text and note:
            return _payload(False, note, next_="改用 params.path 传文件，或 params.text 传密文")
        chain_raw = (
            full._as_text(params.get("chain"))
            or full._as_text(params.get("codec"))
            or full._as_text(params.get("codecs"))
        )
        codecs = [item.strip().lower() for item in re.split(r"[,>\s]+", chain_raw) if item.strip()]
        if not codecs:
            # 没指定算法时不要直接失败：自动识别更接近模型/用户的真实意图（显式 codec 仍然优先）
            result = fx.decode_auto(text)
            chain = list(result.get("chain") or [])
            ok = bool(result.get("ok"))
            return _payload(
                ok,
                f"未指定 codec，已自动识别：{'→'.join(chain) if chain else '原文已是可读文本'}"
                f"（评分 {result.get('score')}，停止原因 {result.get('stop')}）",
                key=[f"结果：{_decode_preview(str(result.get('text') or ''), 300)}"] if ok else [],
                evidence=[f"输入 {label}，{len(text)} 字符；可用 codec 白名单 {len(fx.CODECS)} 个"],
                next_="结果对就结束；要按指定顺序解就传 params.codec 或 params.chain（如 base64,gzip）",
                data=result,
            )
        blob = text
        layers: list[dict[str, Any]] = []
        for codec in codecs:
            step = fx.decode_once(blob, codec)
            layers.append({"codec": codec, "ok": bool(step.get("ok")), "note": str(step.get("note") or "")})
            if not step.get("ok"):
                break
            blob = str(step.get("text") if step.get("text") is not None else "")
        last_ok = bool(layers) and bool(layers[-1].get("ok"))
        key = [f"结果：{_decode_preview(blob, 300)}"] if last_ok else []
        key += [f"{row['codec']}：{'ok' if row['ok'] else '失败'}{('— ' + row['note']) if row['note'] else ''}" for row in layers]
        if note:
            key.append(note)
        payload = _payload(
            last_ok,
            f"按链解码 {len(codecs)} 层：{' → '.join(row['codec'] for row in layers)}"
            f"（{'全部成功' if last_ok else '第 ' + str(len(layers)) + ' 层失败'}）",
            key=key,
            evidence=[f"输入 {label}，{len(text)} 字符；codec 白名单 {len(fx.CODECS)} 个"],
            next_="继续解下一层就把结果放进 sub=auto；失败就换 codec 或用 sub=auto 自动试" if last_ok
            else "看上面失败层的 note；可用 sub=auto 让它自己试，或用 sub=technique 查对应技巧",
            data={"layers": layers, "result": _clip(blob, 400)},
        )
        if last_ok:
            _decode_capture(payload, task=task, params=params, note=f"按链解码 {'→'.join(codecs)}")
        return payload

    if sub == "jwt":
        text, label, note = _decode_text(params, task)
        if not text and note:
            return _payload(False, note, next_="把 JWT 整串放进 params.text（形如 aaa.bbb.ccc）")
        result = fx.jwt_decode(text.strip())
        if not result.get("ok"):
            return _payload(False, f"JWT 解析失败：{result.get('error') or result.get('note')}", next_="确认是三段点分的 JWT（header.payload.signature）")
        header = result.get("header") or {}
        payload_obj = result.get("payload") or {}
        key = [f"alg={result.get('alg')}，type={header.get('typ') or '—'}，签名长度 {result.get('signature_len')}"]
        key += [f"{name}={_clip(str(value), 80)}" for name, value in list(payload_obj.items())[:8]]
        for warning in result.get("warnings") or []:
            key.append(f"警告：{warning}")
        return _payload(
            True,
            f"JWT 解析：alg={result.get('alg')}，{len(payload_obj)} 个声明（只解析不校验签名）",
            key=key,
            evidence=["base64url 解码 header/payload；签名未验证，不可当认证结论"],
            next_="要验签需要密钥（本工具不做破解）；alg=none 说明服务端可能不校验签名" if result.get("warnings") else "只解析不验签；要验证有效性用目标服务实测",
            data=result,
        )

    data, label, error = _decode_bytes(params, task)
    if error:
        return _payload(False, error, next_="检查 path/hex/text 参数；示例见 dah_help query=decode")

    if sub == "detect":
        info = fx.analyze_bytes(data, name=label)
        known = info.get("kind") not in (None, "", "unknown")
        return _payload(
            known,
            f"类型识别：{info.get('kind')}（{info.get('desc')}）" if known else "未识别出已知格式（不能据此判断它是加密的）",
            key=_decode_type_lines(info),
            evidence=[f"sha256={str(info.get('sha256'))[:16]}…", f"大小 {_decode_size(len(data))}", f"熵 {float(info.get('entropy') or 0):.2f}/8"],
            next_=(info.get("next") or [""])[0] or "sub=strings 看可打印串；sub=entropy 找高熵段",
            data=info,
        )

    if sub == "entropy":
        whole = fx.shannon(data)
        blocks = fx.block_entropy(data)
        high = int(blocks.get("high_blocks") or 0)
        total = int(blocks.get("blocks") or 0)
        verdict = (
            "接近随机 → 已加密/已压缩/已加壳" if whole > 7.5
            else "偏高 → 可能压缩或编码" if whole > 6.5
            else "中等 → 混合内容（代码+数据）" if whole > 4.5
            else "低 → 文本/结构化数据/大量重复"
        )
        return _payload(
            True,
            f"熵 {whole:.2f}/8（{verdict}）",
            key=[
                f"块均值 {float(blocks.get('mean') or 0):.2f}，最高块 {float(blocks.get('max') or 0):.2f}，高熵块 {high}/{total}（块大小 {blocks.get('block') or 4096} 字节）",
                f"判据：>7.5 接近随机；7.2~7.5 可疑加壳；<4.5 文本/代码",
                f"大小 {_decode_size(len(data))}，可打印占比 {fx.printable_ratio(data):.0%}",
            ],
            evidence=[f"Shannon 熵，分块统计；块数 {total}"],
            next_="高熵且是 PE/ELF → sub=bin 看加壳线索；文本高熵 → sub=auto 试解码；压缩包 → sub=archive",
            data={"entropy": whole, "blocks": blocks},
        )

    if sub == "strings":
        min_len = full._as_int(params.get("min_len"), 4, minimum=2, maximum=64)
        mode = (full._as_text(params.get("mode")) or "both").lower()
        query = full._as_text(params.get("query")).strip()
        if query:
            # 带过滤词时分片提取：forensic.extract_strings 的结果按 offset 截断到
            # MAX_MEMBERS(2000) 条，大文件里靠后的串会被砍掉（过滤就永远搜不到）。
            # 分片后每片各自有一份配额，覆盖全文件；代价是跨片边界的超长串可能被切断。
            chunk = 128 * 1024
            items = []
            for start in range(0, max(1, len(data)), chunk):
                for item in fx.extract_strings(data[start:start + chunk], min_len=min_len, mode=mode, limit=2000):
                    merged = dict(item)
                    merged["offset"] = int(merged.get("offset") or 0) + start
                    items.append(merged)
                if len(items) >= 40000:
                    break
        else:
            items = fx.extract_strings(data, min_len=min_len, mode=mode, limit=400)
        if query:
            try:
                pattern = re.compile(query) if full._as_bool(params.get("regex"), False) else None
            except re.error:
                pattern = None
            items = [
                item for item in items
                if (pattern.search(str(item.get("text"))) if pattern else query.lower() in str(item.get("text")).lower())
            ]
        key = [f"[{int(item.get('offset') or 0):08x}] {_clip(str(item.get('text')), 120)}" for item in items[:limit]]
        return _payload(
            True,
            f"提取可打印串 {len(items)} 条（min_len={min_len}，mode={mode}）" + (f"，筛「{_clip(query, 30)}」" if query else ""),
            key=key,
            evidence=[f"UTF-8（含中文）+ UTF-16LE 交叉提取；输入 {_decode_size(len(data))}"
                      + ("；宽字符（UTF-16 中文）请用 mode=utf16" if mode not in ("utf16", "utf-16", "utf16le") else "")],
            next_="串里找 http/url/路径/密钥；要过滤用 params.query（regex=true 支持正则）",
            data={"count": len(items), "items": items[:80]},
        )

    if sub == "xor":
        key_raw = full._as_text(params.get("key"))
        if key_raw:
            result = fx.xor_with_key(data, key_raw.encode("utf-8", "surrogatepass"))
            ok = bool(result.get("ok"))
            return _payload(
                ok,
                f"按给定 key 异或：{_clip(key_raw, 20)}（{'得到文本' if ok else '结果含大量不可打印字节'}）",
                key=[f"结果：{_decode_preview(str(result.get('text') or ''), 300)}"] if ok else [],
                evidence=[f"key 长度 {len(key_raw)}；滚动异或"],
                next_="结果不可读就说明 key 不对或不是 XOR",
                data=result,
            )
        if not data:
            return _payload(False, "xor 需要输入字节", next_="传 params.path / params.hex / params.text")
        result = fx.xor_bruteforce(data, top=limit)
        candidates = list(result.get("candidates") or [])
        best = candidates[0] if candidates else {}
        key = [
            f"key=0x{int(row.get('key') or 0):02x}（{row.get('key')}）评分 {row.get('score')} 预览：{_decode_preview(str(row.get('preview') or ''), 160)}"
            for row in candidates[:limit]
        ]
        ok = bool(candidates) and int(best.get("score") or 0) >= 40
        return _payload(
            ok,
            f"单字节 XOR 爆破：{len(candidates)} 个候选，最佳 0x{int(best.get('key') or 0):02x}（评分 {best.get('score') or 0}）"
            if candidates else "单字节 XOR 爆破：无候选",
            key=key,
            evidence=[str(result.get("note") or "0..255 全扫，按可读性评分排序")],
            next_="最高分候选可直接当明文；都不可读 → 可能是多字节 XOR/压缩/加密",
            data=result,
        )

    if sub == "hash":
        text_value = (full._as_text(params.get("text")) or "").strip() or (str(task or "").strip() if _HASH_LIKE.match(str(task or "").strip()) else "")
        if text_value and _HASH_LIKE.match(text_value):
            result = fx.hash_identify(text_value)
            return _payload(
                bool(result.get("ok")),
                f"哈希识别：{len(result.get('candidates') or [])} 个候选（{result.get('length')} 字符，{result.get('charset')}）",
                key=["、".join(str(item) for item in (result.get("candidates") or [])) or "无候选"],
                evidence=[str(result.get("note") or "按长度/字符集/前缀匹配，不能唯一确定算法")],
                next_="要确认算法就用 hashcat --example-hashes 对照，或让目标系统实测",
                data=result,
            )
        result = fx.hash_compute(data)
        hashes = result.get("hashes") or {}
        return _payload(
            bool(result.get("ok")),
            f"摘要计算（{label}，{_decode_size(len(data))}）",
            key=[f"{name}={value}" for name, value in hashes.items()],
            evidence=[f"标准库 hashlib/zlib.crc32；输入 {len(data)} 字节"],
            next_="要识别一个哈希值而不是计算：把哈希串放 params.text（32/40/64/128 位）",
            data=result,
        )

    if sub == "archive":
        path = _decode_path(params)
        want_extract = bool(full._as_text(params.get("out")) or full._as_text(params.get("outdir"))) or full._as_bool(params.get("extract"), False)
        if path is None:
            return _payload(False, "archive 需要 params.path（压缩包路径）", next_="示例：{\"sub\":\"archive\",\"path\":\"a.zip\"}")
        info = fx.archive_info(path, name=path.name)
        if not info.get("ok"):
            return _payload(False, f"压缩包解析失败：{info.get('error') or info.get('note')}", next_="先用 sub=detect 确认格式；rar/7z 本工具只识别不解包")
        if info.get("encrypted") and not want_extract:
            members = info.get("members") or []
            return _payload(
                False,
                f"压缩包已加密（{info.get('encryption')}，{len(info.get('encrypted_members') or [])}/{len(members)} 个成员）",
                key=[f"成员 {row.get('name')}（{_decode_size(int(row.get('size') or 0))}，加密）" for row in members[:limit]],
                evidence=["加密检测来自 ZIP flag_bits/extra 字段；本工具不做破解"],
                next_="用你自己的密码在合法工具里解；本工具只做识别与取证",
                data=info,
            )
        if want_extract:
            outdir, error = _decode_outdir(params, path.stem)
            if error or outdir is None:
                return _payload(False, error or "解压目标目录不可用", next_="把 out 指定到工作区或 data/ 下的目录")
            result = fx.archive_extract(path, outdir, overwrite=full._as_bool(params.get("overwrite"), False))
            extracted = list(result.get("extracted") or [])
            skipped = list(result.get("skipped") or [])
            return _payload(
                bool(result.get("ok")),
                f"解压 {len(extracted)} 个文件到 {outdir}" + (f"，跳过 {len(skipped)} 个" if skipped else ""),
                key=[f"{row.get('name')}（{_decode_size(int(row.get('size') or 0))}）" for row in extracted[:limit]]
                + [f"跳过 {row.get('name')}：{row.get('reason')}" for row in skipped[:3]],
                evidence=[f"路径穿越/超大小/超比例已拦截；总共 {_decode_size(int(result.get('total_size') or 0))}"],
                next_="解出文件后可继续 sub=detect 看里面是什么" if extracted else "看 skipped 原因（加密/越界/超限）",
                data=result,
            )
        members = list(info.get("members") or [])
        return _payload(
            True,
            f"压缩包：{info.get('format')}，{info.get('count')} 个成员，加密：{'是' if info.get('encrypted') else '否'}",
            key=[f"{row.get('name')}（{_decode_size(int(row.get('size') or 0))}，压缩后 {_decode_size(int(row.get('compressed') or 0))}）" for row in members[:limit]]
            + ([f"嵌套：{row.get('name')}（{row.get('kind')}）" for row in (info.get("nested") or [])[:3]] if info.get("nested") else [])
            + ([f"可疑：{item}" for item in (info.get("suspicious") or [])[:3]] if info.get("suspicious") else []),
            evidence=[str(info.get("note") or "只列成员，不解压"), f"注释：{_clip(str(info.get('comment') or '—'), 60)}"],
            next_="要解压传 params.out=<目录>（或 extract=true）；加密包不破解",
            data=info,
        )

    if sub in ("bin", "pyc", "png", "pdf"):
        handler = {"bin": fx.bin_info, "pyc": fx.pyc_info, "png": fx.png_info, "pdf": fx.pdf_info}[sub]
        info = handler(data)
        if not info.get("ok"):
            return _payload(False, f"{sub} 解析失败：{info.get('error') or info.get('note') or '不是该格式'}", next_="先用 sub=detect 看真实类型")
        return _payload(True, _decode_struct_conclusion(sub, info), key=_decode_struct_lines(sub, info, limit),
                        evidence=[f"输入 {_decode_size(len(data))}；只做静态解析，不执行内容"],
                        next_=_decode_struct_next(sub, info), data=info)

    # 兜底（理论上不可达：sub 已在白名单内）
    return _payload(False, f"decode 未处理 sub={sub}", next_=f"sub 取：{'/'.join(DECODE_SUBS)}")


def _decode_type_lines(info: dict[str, Any]) -> list[str]:
    """detect/auto 共用的类型摘要行。"""
    kind = info.get("kind") or "unknown"
    lines = [
        f"类型：{kind}（{info.get('desc') or '未知'}；{info.get('group')}；置信度 {info.get('confidence') or 'low'}）",
        f"熵 {float(info.get('entropy') or 0):.2f}/8，可打印 {float(info.get('printable_ratio') or 0):.0%}，编码猜测 {info.get('encoding') or '未知'}",
    ]
    for finding in list(info.get("findings") or [])[:4]:
        lines.append(f"线索：{finding.get('signal')} — {finding.get('note')}")
    techniques = list(info.get("techniques") or [])
    if techniques:
        lines.append("命中技巧：" + "、".join(str(item) for item in techniques[:5]))
    return lines


def _decode_struct_conclusion(sub: str, info: dict[str, Any]) -> str:
    """bin/pyc/png/pdf 的一句话结论。"""
    if sub == "bin":
        return f"{str(info.get('format')).upper()} 文件（{info.get('arch')}，{info.get('bits')} 位），入口 0x{int(info.get('entry') or 0):x}，{len(info.get('sections') or [])} 个节"
    if sub == "pyc":
        return f"Python 字节码 {info.get('version')}（magic {info.get('magic')}；本工具不反编译）"
    if sub == "png":
        return f"PNG {info.get('width')}x{info.get('height')}，位深 {info.get('bit_depth')}，{len(info.get('chunks') or [])} 个块"
    return f"PDF {info.get('version')}，{info.get('objects')} 个对象，加密：{'是' if info.get('encrypted') else '否'}，JS：{'有' if info.get('has_js') else '无'}"


def _decode_struct_lines(sub: str, info: dict[str, Any], limit: int) -> list[str]:
    """bin/pyc/png/pdf 的关键行。"""
    lines: list[str] = []
    if sub == "bin":
        packed = info.get("packed") or {}
        if info.get("timestamp"):
            lines.append(f"编译时间：{info.get('timestamp')}")
        if packed.get("likely"):
            lines.append(f"加壳猜测：{packed.get('packer') or '未识别'}（{'；'.join(str(reason) for reason in (packed.get('reasons') or [])[:4])}）")
        else:
            lines.append("加壳猜测：未见明显特征（不代表一定没加壳）")
        if info.get("dotnet"):
            lines.append(".NET：是（可用 ILSpy/dnSpy 看 IL，本工具不反编译）")
        overlay = info.get("overlay") or {}
        if overlay.get("size"):
            lines.append(f"overlay：{_decode_size(int(overlay.get('size') or 0))}（熵 {float(overlay.get('entropy') or 0):.2f}）")
        imports = info.get("imports") or {}
        if imports.get("count") is not None:
            lines.append(f"导入：{imports.get('count')} 个 DLL（{_clip('、'.join(str(name) for name in (imports.get('dlls') or [])[:5]), 90)}）")
        for section in list(info.get("sections") or [])[:limit]:
            lines.append(f"节 {section.get('name')}：{section.get('vsize')}/{section.get('rawsize')} 字节，熵 {float(section.get('entropy') or 0):.2f}")
        return lines
    if sub == "pyc":
        lines.append(f"flags={info.get('flags')}，mtime={info.get('mtime') or '—'}，源码大小={info.get('source_size') or 0}")
        lines.append("下一步：同版本 Python 用 decompyle3/uncompyle6（第三方），或直接找 .py 源码")
        return lines
    if sub == "png":
        text_chunks = info.get("text") or {}
        for name, value in list(text_chunks.items())[:limit]:
            lines.append(f"文本块 {name}：{_clip(str(value), 120)}")
        if info.get("trailing_bytes"):
            lines.append(f"IEND 之后还有 {_decode_size(int(info.get('trailing_bytes') or 0))}（类型 {info.get('trailing_kind') or 'unknown'}）→ 常见隐写/附加负载")
        lines.append("块列表：" + "、".join(str(row.get("type")) for row in (info.get("chunks") or [])[:12]))
        return lines
    if info.get("encrypted"):
        lines.append("已加密：需要密码（本工具不破解）；可先 sub=strings 看是否泄露线索")
    if info.get("has_embedded"):
        lines.append("含内嵌文件（EmbeddedFile）→ 可用 sub=strings 找文件名后人工提取")
    if info.get("has_js"):
        lines.append("含 JavaScript（/JS、/OpenAction）→ 打开前先隔离环境")
    return lines


def _decode_struct_next(sub: str, info: dict[str, Any]) -> str:
    """bin/pyc/png/pdf 的下一步建议。"""
    if sub == "bin":
        packed = info.get("packed") or {}
        if packed.get("likely"):
            return (f"疑似 {packed.get('packer') or '未知壳'}：先 sub=strings query=UPX 确认；自有样本再用 upx -d 脱壳"
                    "（本工具不脱壳、不改文件）")
        return "要看导入/节区细节读结果里的 log 文件；动态行为需沙箱，本工具不做"
    if sub == "pyc":
        return "只报版本与头部，不反编译；要还原源码需第三方反编译器"
    if sub == "png":
        if info.get("trailing_bytes"):
            return "尾随数据常见是 zip/文本：把尾随部分切出来再用 sub=detect/archive"
        return "隐写需专用工具（zsteg/steghide 等），本工具只做结构检查"
    if info.get("encrypted"):
        return "加密 PDF 需密码（不破解）；有权限时用 qpdf --decrypt 在合法场景处理"
    return "静态结构检查完成；动态打开请放沙箱"


def _capture_allowed(workspace: str) -> bool:
    """是否允许自动沉淀：测试临时目录/显式关闭时不写真实经验库。"""
    import os

    if os.environ.get("DAH_AUTOCAPTURE", "1") == "0":
        return False
    text = str(workspace or "")
    if not text:
        return False
    lowered = text.replace("\\", "/").lower()
    return "pytest-" not in lowered and "/temp/" not in lowered and "/tmp/" not in lowered


def _attach_capture(
    payload: dict[str, Any],
    *,
    task: str,
    workspace: str,
    success: bool,
    task_type: str,
) -> None:
    """交付/验收成功后自动沉淀经验（失败不影响主结果，也不假装成功）。"""
    if not _capture_allowed(workspace):
        return
    try:
        from . import experag

        result = experag.capture(
            task=str(task or "")[:400],
            task_type=task_type,
            result="ok" if success else "failed",
            project_key=Path(workspace).name,
            workspace=workspace,
            notes=[],
        )
        if result.get("recorded"):
            payload.setdefault("key", []).append(f"经验已沉淀：{result.get('recorded')} 条（learn sub=search 可查）")
    except Exception as exc:  # noqa: BLE001 - 经验沉淀失败绝不能影响交付结论
        payload.setdefault("key", []).append(f"经验沉淀跳过（{type(exc).__name__}）")


#: action → handler（register 顺序固定，便于测试）
HANDLERS: dict[str, Callable[[str, dict[str, Any], int], dict[str, Any]]] = {
    "help": _act_help,
    "deliver": _act_deliver,
    "verify": _act_verify,
    "diagnose": _act_diagnose,
    "reason": _act_reason,
    "think": _act_think,
    "research": _act_research,
    "spec": _act_spec,
    "design": _act_design,
    "vision": _act_vision,
    "computer": _act_computer,
    "recall": _act_recall,
    "context": _act_context,
    "bigproject": _act_bigproject,
    "code": _act_code,
    "calc": _act_calc,
    "decode": _act_decode,
    "learn": _act_learn,
    "capability": _act_capability,
    "bridge": _act_bridge,
}

#: kit 家族 handler（注册表生成；签名 (sub, task, params, budget) -> payload）
HANDLERS.update(kit.HANDLERS_EXT)


#: 顶层控制字段（其余顶层字段一律当参数并入 params）
_RESERVED_ARGS: frozenset[str] = frozenset({"action", "task", "params", "budget_tokens"})


#: 「参数传了但没被读」的追踪与提示已下沉到 `dah/kit/track.py`（flow 每一步共用同一套机制）
_TrackedParams = kit.track.TrackedParams


def _param_candidates(action: str, tracked: "_TrackedParams") -> tuple[str, ...]:
    """参数名的候选集：本 sub 的**声明参数** + 实际被读到的参数名。"""
    return kit.track.candidates(action, tracked, kit.REGISTRY.sub_params)


def _param_notice(action: str, tracked: "_TrackedParams") -> str:
    """「参数传了但没被读」的诚实提示；只在能给出相近参数名时才说（高精度优先）。"""
    return kit.track.notice(action, tracked, kit.REGISTRY.sub_params)


def _merge_params(args: dict[str, Any]) -> dict[str, Any]:
    """合并 params 与顶层宽松参数（模型常把 workspace/query/path 放顶层）。

    v1.0 起不再维护参数白名单：11 个能力家族有几十个参数，白名单漏一个就是「参数静默
    丢失」的隐蔽 bug；而 MCP inputSchema 的顶层只有 action/task/params/budget_tokens
    四个字段，本来就不存在需要过滤的噪声。规则：除保留字段外，一切非空标量/列表/对象并入。
    """
    params = args.get("params")
    merged: dict[str, Any] = dict(params) if isinstance(params, dict) else {}
    for name, value in (args or {}).items():
        if name in _RESERVED_ARGS or name in merged or value is None:
            continue
        if isinstance(value, (str, int, float, bool, list, dict)) and value != "":
            merged[name] = value
    return merged


def _boost_lines(task: str, params: dict[str, Any]) -> list[str]:
    """路由歧义/失败时自动补上下文（经验+教训+账本），失败静默降级。"""
    text = str(task or "").strip()
    if not text:
        return []
    try:
        from . import ctxbuild

        result = ctxbuild.boost(
            text,
            workspace=full._as_text(params.get("workspace")),
            limit=3,
            budget_chars=500,
        )
        lines = [str(line) for line in (result.get("lines") or []) if str(line).strip()]
        return [f"相关上下文：{_clip(line, 160)}" for line in lines[:3]]
    except Exception:  # noqa: BLE001 - 补上下文失败不影响主流程
        return []


#: 交叉提示只对「确定性、零成本、高收益」的 action 生效（避免噪音）
_CROSS_HINT_TARGETS: tuple[str, ...] = ("decode", "calc", "code", "diagnose")

#: 交叉提示的最低信号分（3=强证据，避免弱词误报）
_CROSS_HINT_MIN_SCORE = 3


def _cross_hint(action: str, task: str) -> str:
    """模型显式选了别的 action，但文本强信号指向另一个确定性 action → 追加一句提示。

    只提示、不改变行为（不偷偷换 action）：DSH 里模型自己决定要不要改调，
    这样既提高"第一时间想到 DAH"的概率，又不会让结果不可预期。
    """
    text = str(task or "").strip()
    if not text or action in _CROSS_HINT_TARGETS:
        return ""
    if action not in HANDLERS and action not in kit.HANDLERS_EXT:
        return ""
    try:
        routed, score, _candidates = classify(text)
    except Exception:  # noqa: BLE001 - 提示失败绝不影响主流程
        return ""
    if routed in _CROSS_HINT_TARGETS and routed != action and score >= _CROSS_HINT_MIN_SCORE:
        return f"这段文本更像 {routed}（信号分 {score}），可先 action={routed} 再回来"
    return ""


def _execute_payload(
    action: str,
    task: str,
    params: dict[str, Any],
    budget: int,
    *,
    raw_action: str = "",
) -> dict[str, Any]:
    """执行单个 action 并返回 payload（不落盘、不裁剪）。

    这是 dispatch 与 `kit.flow` 共用的执行内核：老 action 走 HANDLERS，kit 家族走注册表，
    两条路都保证「内部异常 → 可读失败」，绝不把异常抛到 MCP 协议层。
    """
    if action in kit.HANDLERS_EXT:
        return kit.call(action, task, params, budget)
    handler = HANDLERS.get(action)
    if handler is None:
        return _payload(
            False,
            f"不认识的 action：{raw_action or action}",
            key=[f"{item}（{(ACTION_DOC.get(item) or {}).get('args', '')}）" for item in ACTIONS[:8]],
            next_="调 dah_help 看全部 action（也可只传 task 自动路由）",
        )
    try:
        return handler(task, params, budget)
    except full.ToolUnavailable as exc:
        return _payload(
            False,
            _clip(f"{type(exc).__name__}: {exc}", 200),
            next_="先 action=bridge 检查本机 sidecar；或换不需要 sidecar 的 action",
        )
    except (ValueError, FileNotFoundError, KeyError) as exc:
        return _payload(
            False,
            _clip(f"{type(exc).__name__}: {exc}", 200),
            next_="改 params 后重试；action=help 看参数样例",
        )
    except Exception as exc:  # noqa: BLE001 - 任何内部异常都要变成可读降级，不抛协议层
        traceback.print_exc(file=sys.stderr)
        return _payload(
            False,
            _clip(f"内部异常 {type(exc).__name__}: {exc}", 200),
            next_="换参数重试；持续失败用 action=bridge 检查环境，或看 stderr 日志",
        )


def dispatch(args: dict[str, Any]) -> dict[str, Any]:
    """工具入口：action 缺失时按 task 自动路由；永远返回单块紧凑文本（不抛到协议层）。"""
    started = time.perf_counter()
    budget = full._as_int(args.get("budget_tokens"), DEFAULT_BUDGET, minimum=MIN_BUDGET, maximum=MAX_BUDGET)
    task = full._as_text(args.get("task"))
    params = _merge_params(args)
    raw_action = full._as_text(args.get("action")).strip().lower()
    action = ALIASES.get(raw_action, raw_action)

    if not action:
        if not task:
            return _finish(
                "help",
                _payload(
                    False,
                    "需要 action 或 task（自然语言任务会自动路由）",
                    key=['示例：{"task":"Python 的 GIL 是什么"}', '示例：{"action":"deliver","task":"做一个命令行待办工具"}'],
                    next_="不确定 action 就调 dah_help，或直接传 task 自动路由",
                ),
                started,
                budget,
            )
        routed, score, candidates = classify(task)
        if not routed or score <= 0:
            boost = _boost_lines(task, params)
            return _finish(
                "help",
                _payload(
                    False,
                    f"没能从任务文本路由出 action：{_clip(task, 80)}",
                    key=boost + [f"{item}（{(ACTION_DOC.get(item) or {}).get('when', '')}）" for item in ACTIONS[:6]],
                    next_="调 dah_help 看全部 action，或显式传 action=<名字>"
                    + ("；已按经验/账本自动补了上下文" if boost else ""),
                ),
                started,
                budget,
            )
        if _ambiguous(routed, score, candidates):
            alternatives = "、".join(f"{item}({value})" for item, value in candidates)
            boost = _boost_lines(task, params)
            return _finish(
                routed,
                _payload(
                    False,
                    f"任务文本有歧义，最可能 {routed}；候选：{alternatives}",
                    key=boost + [f"action={item} 可显式指定" for item in [candidate for candidate, _ in candidates]],
                    next_=f"确认后传 action={routed} 重试，或看 dah_help",
                ),
                started,
                budget,
            )
        action = routed
        params.setdefault("_routed_from_task", True)

    tracked = _TrackedParams(params)
    payload = _execute_payload(action, task, tracked, budget, raw_action=raw_action)
    heads: list[str] = []
    hint = _cross_hint(action, task)
    if hint:
        heads.append("提示：" + hint)
    param_notice = _param_notice(action, tracked)
    if param_notice:
        heads.append(param_notice)
    # 「边学边做」提醒：有匹配的已沉淀工具 / 刚写的脚本值得沉淀（只加 ≤2 行，不改行为）
    try:
        bank_hints = kit.bankops.hint_lines(task, action, tracked, payload) if hasattr(kit, "bankops") else []
    except Exception:  # noqa: BLE001 - 提示层永不影响主流程
        bank_hints = []
    heads.extend(bank_hints)
    if heads:
        # 放在最前面：预算是从尾部砍关键行的，提示不能被裁掉（否则等于没提示）
        payload["key"] = heads + list(payload.get("key") or [])
    return _finish(action, payload, started, budget)


#: 把「执行但不落盘」的入口注入 kit：flow 家族靠它把多步编排压成一次调用。
kit.set_dispatcher(_execute_payload)


def tool_dah(args: dict[str, Any]) -> dict[str, Any]:
    """MCP 工具 `dah` 的 handler（返回 {"text": 单块文本}）。"""
    return dispatch(dict(args or {}))


def tool_help(args: dict[str, Any]) -> dict[str, Any]:
    """MCP 工具 `dah_help` 的 handler。"""
    query = full._as_text((args or {}).get("query"))
    return dispatch({"action": "help", "params": {"query": query}})


# ---------------------------------------------------------------------------
# server 组装
# ---------------------------------------------------------------------------
class ToolgroupServer(MCPServer):
    """单块文本输出的 MCP server（覆盖 `_tool_result`：不带第二块 JSON/structuredContent）。"""

    def _tool_result(self, data: dict[str, Any]) -> dict[str, Any]:
        text = str(data.get("text") or data.get("summary") or "")
        return text_result(text, is_error=bool(data.get("is_error")), data=None)


def build_server(*, name: str = SERVER_NAME, version: str = VERSION) -> ToolgroupServer:
    """创建只含 2 个工具的 MCP server（顺序固定：dah → dah_help）。"""
    server = ToolgroupServer(name=name, version=version, instructions=INSTRUCTIONS, log_prefix="[dah-toolgroup]")
    server.register_tool(
        "dah",
        "本地确定性内核（单块）。优先调它：乱码/编码/压缩包→decode；报错→diagnose；"
        "Excel/Word/PDF 文档、JSON/CSV 数据、时区时间、图片→doc/data/time/media；算数→calc。"
        "文件/文本/网络/系统/存储/报告/多步/代码/交付/设计/经验/自造工具 省略action自动路由；"
        "做不了再自己造工具；不确定看dah_help。",
        {
            "action": prop("string", "能力；省略自动路由", enum=list(ACTIONS)),
            "task": prop("string", "任务/报错/需求", default=""),
            "params": prop("object", "参数对象（sub/path/text/query…）", default={}),
            "budget_tokens": prop("integer", "预算 600（120~4000）", default=DEFAULT_BUDGET),
        },
        [],
        tool_dah,
    )
    server.register_tool(
        "dah_help",
        "目录：action 何时用/参数/示例（query 过滤）",
        {"query": prop("string", "过滤词", default="")},
        [],
        tool_help,
    )
    return server


def selftest() -> int:
    """确定性自测：跑几个廉价 action，打印 JSON；0=全过，1=有失败。"""
    cases = [
        {"action": "help"},
        {"action": "capability"},
        {"action": "design", "task": "SaaS 数据看板 深色"},
        {"action": "spec", "params": {"sub": "intent", "text": "做一个命令行待办工具"}},
        {"action": "reason", "params": {"mode": "decision", "text": "选存储方案", "options": ["sqlite", "json"], "criteria": ["简单", "性能"]}},
        {"action": "calc", "params": {"expr": "0.1 + 0.2"}},
        {"action": "decode", "params": {"sub": "auto", "text": "SGVsbG8sIERBSCE="}},
        {"action": "decode", "params": {"sub": "technique", "limit": 2}},
        {"action": "code", "params": {"sub": "map", "workspace": str(Path(__file__).parent), "limit": 20}},
        {"action": "learn", "params": {"sub": "stats"}},
        # v1.0 kit 家族（只跑只读子命令，selftest 不留副作用）
        {"action": "file", "params": {"sub": "list", "path": ".", "limit": 5}},
        {"action": "text", "params": {"sub": "stats", "text": "hello 世界\n第二行"}},
        {"action": "data", "params": {"sub": "json", "text": '{"a":1,"b":[2,3]}'}},
        {"action": "sys", "params": {"sub": "info"}},
        {"action": "time", "params": {"sub": "now"}},
        {"action": "flow", "params": {"sub": "plan", "steps": [{"action": "sys", "sub": "info"}]}},
        {"task": "Python 的 GIL 是什么"},
    ]
    rows = []
    ok = True
    for case in cases:
        result = dispatch(case)
        text = str(result.get("text") or "")
        passed = text.startswith("DAH[") and "log：" in text and est_tokens(text) <= 800
        ok = ok and passed
        rows.append({"case": case, "ok": passed, "tokens": est_tokens(text), "head": text.splitlines()[0] if text else ""})
    print(json.dumps({"ok": ok, "cases": rows}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """入口：默认启动 stdio MCP server；--list-tools/--version/--selftest 为诊断模式。"""
    full._ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="python -m dah.toolgroup",
        description="DAH 工具组 MCP server（stdio，2 个工具，单块结果，token 优先）",
    )
    parser.add_argument("--list-tools", action="store_true", help="打印工具清单 JSON 后退出（诊断用）")
    parser.add_argument("--version", action="store_true", help="打印版本后退出")
    parser.add_argument("--selftest", action="store_true", help="跑确定性自测后退出")
    parsed = parser.parse_args(argv)
    if parsed.version:
        print(f"{SERVER_NAME} {TOOLGROUP_VERSION} (toolgroup)")
        return 0
    if parsed.selftest:
        return selftest()
    server = build_server()
    if parsed.list_tools:
        print(json.dumps(server.tool_specs(), ensure_ascii=False, indent=2))
        return 0
    try:
        # 只有走到这里才是**真的服务进程**（DSH 拉起的常驻 stdio）。给账本行打上来源，
        # 复盘时才能把「真实调用」与「本地探针/脚本调用」分开：
        # 实测 8,075 行账本里 decode 有 3,872 次（32.7% 失败），绝大部分是本项目的
        # 验收/基准脚本在进程内反复调出来的，混在一起会把「失败率」读成质量指标。
        os.environ.setdefault("DAH_LEDGER_SOURCE", "mcp")
        return server.run()
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
