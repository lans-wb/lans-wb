"""DAH Kit 内核：能力注册表（单一事实来源）。

为什么要有这一层（v1.0 架构决定）：

- v0.7 的 20 个 action 是散落在 `toolgroup.py` 里的：`ACTIONS` 一处、`ACTION_DOC` 一处、
  `_KEYWORDS` 一处、`HANDLERS` 一处、`HELP_GROUPS` 一处、测试再各写一遍。
  加一个能力要改 6 个地方，漏一个就出现「schema 有、路由不知道、help 不显示」的漂移。
- 本模块把「一个能力是什么」收敛成一个 `Spec` 对象：名字、子命令、何时用、参数、示例、
  路由关键词、成本等级、安全标签、实现模块。schema 的 enum、`dah_help` 目录、自动路由、
  `capability` 报告、文档表格**全部由注册表生成**，加能力=加一个家族模块，不动 schema。
- 注册表还能自检（`validate()`）：名字冲突、子命令重复、示例非法 JSON、关键词权重越界、
  跨家族同权重关键词撞车（路由歧义源）都会被抓出来，并由契约测试守住。

约定（家族模块必须遵守，见 `docs/KIT_CONTRACT.md`）：

- 模块级 `SPEC: Spec` + `run(sub, task, params, budget) -> payload`。
- 子命令按「默认子命令必须只读/幂等」排序（第一个是默认）。
- 不许在 import 期做 I/O、连网、读大文件（延迟到 handler 内）。
- handler 只返回 payload（不打印、不抛协议层异常）；失败必须诚实（`ok=False` + 下一步）。
"""

from __future__ import annotations

import difflib
import importlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

#: 统一 handler 签名：(sub, task, params, budget) -> payload
Handler = Callable[[str, str, dict[str, Any], int], dict[str, Any]]

#: action 名允许的形态（小写短词，便于 enum 省 token）
NAME_RE = re.compile(r"^[a-z][a-z0-9]{1,11}$")

#: 子命令名允许的形态（比 action 宽松：允许连字符，如 write-xlsx / md2html）
SUB_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")

#: 子命令参数声明 token 的形态：参数名 + 可选标记（`start` 必需、`lines?` 可选）
PARAM_TOKEN_RE = re.compile(r"^([a-z][a-z0-9_]{0,23})(\?)?$")


def split_arg_words(raw: str) -> tuple[str, ...]:
    """把参数声明拆成**词表**（供「按参数名反查」用，不做格式校验）。

    家族级 `args` 允许 `url|urls?`、`body|json|form?` 这种「多选一」写法，
    拆开才能让模型用 `urls`/`json` 这类词反查到家族。
    """
    words: list[str] = []
    for chunk in str(raw or "").split(","):
        for part in chunk.split("|"):
            word = part.strip().rstrip("?").strip().lower()
            if word and word not in words:
                words.append(word)
    return tuple(words)

#: 安全标签白名单（capability/审计据此汇总）
SAFETY_TAGS: frozenset[str] = frozenset(
    {
        "fs:read",
        "fs:write",
        "fs:delete",
        "net:http",
        "proc:spawn",
        "sys:info",
        "clipboard",
        "state:write",
        "media:decode",
        "doc:read",
    }
)

#: 成本等级（help/capability 用来提示预期耗时）
COSTS: tuple[str, ...] = ("fast", "medium", "slow")

#: payload 的标准键（handler 返回值会被规范化成这个形状）
PAYLOAD_KEYS: tuple[str, ...] = ("ok", "conclusion", "key", "evidence", "next", "data")


@dataclass(frozen=True, slots=True)
class Sub:
    """一个子命令的文档（用于 help 明细与未知 sub 的提示）。

    `args` 是**参数面声明**，格式固定为逗号分隔的 `名字` / `名字?`（`?` = 可选），
    例如 `path, start?, lines?`；留空表示「该子命令不需要参数」。
    这份声明是模型能查到「该传哪个参数名」的唯一来源，因此必须可解析
    （`validate_args` 守住格式，改了格式契约测试会失败）。
    """

    name: str
    when: str
    args: str = ""

    def __post_init__(self) -> None:
        if not SUB_NAME_RE.match(self.name):
            raise ValueError(f"非法子命令名：{self.name!r}")
        if not self.when.strip():
            raise ValueError(f"子命令 {self.name} 缺 when 说明")

    # ---- 参数面（args 的可解析视图）---------------------------------------
    @property
    def param_tokens(self) -> tuple[str, ...]:
        """原始声明 token（保留 `?`）。"""
        raw = str(self.args or "").strip()
        if not raw:
            return ()
        return tuple(part.strip() for part in raw.split(",") if part.strip())

    @property
    def params(self) -> tuple[tuple[str, bool], ...]:
        """(参数名, 是否可选) 列表；解析不了的 token 由 `validate_args` 报错。"""
        out: list[tuple[str, bool]] = []
        for token in self.param_tokens:
            match = PARAM_TOKEN_RE.match(token)
            if match is not None:
                out.append((match.group(1), bool(match.group(2))))
        return tuple(out)

    @property
    def param_names(self) -> tuple[str, ...]:
        return tuple(name for name, _optional in self.params)

    def params_text(self) -> str:
        """紧凑展示（去掉逗号后的空格，省 token）。"""
        return ",".join(self.param_tokens)

    def label(self) -> str:
        """help 明细行标签：`read（path,start?,lines?）`；无参数时只给名字。"""
        text = self.params_text()
        return f"{self.name}（{text}）" if text else self.name

    def validate_args(self) -> list[str]:
        """参数声明的格式自检（空 = 合规）。"""
        problems: list[str] = []
        raw = str(self.args or "").strip()
        if raw:
            for part in raw.split(","):
                token = part.strip()
                if not token:
                    problems.append(f"{self.name}: args 有空 token（{raw!r}）——多个参数用逗号分隔，不能留空项")
                    continue
                if PARAM_TOKEN_RE.match(token) is None:
                    problems.append(
                        f"{self.name}: args token 不合法 {token!r}（只能是 name 或 name?，多个用逗号分隔）"
                    )
        names = [name for name, _optional in self.params]
        duplicated = sorted({name for name in names if names.count(name) > 1})
        if duplicated:
            problems.append(f"{self.name}: args 参数重复 {duplicated}")
        return problems


@dataclass(frozen=True, slots=True)
class Spec:
    """一个能力家族（= 一个 top-level action）的完整声明。"""

    name: str
    subs: tuple[Sub, ...]
    when: str
    args: str
    example: str
    keywords: Mapping[str, int]
    module: str
    handler: str = "run"
    cost: str = "fast"
    safety: tuple[str, ...] = ()
    aliases: Mapping[str, str] = field(default_factory=dict)
    notes: str = ""

    # ---- 派生属性 ---------------------------------------------------------
    @property
    def sub_names(self) -> tuple[str, ...]:
        return tuple(sub.name for sub in self.subs)

    @property
    def arg_words(self) -> tuple[str, ...]:
        """家族级参数名词表（`url|urls?, query?, …` → url/urls/query/…）。"""
        return split_arg_words(self.args)

    @property
    def default_sub(self) -> str:
        return self.subs[0].name if self.subs else ""

    @property
    def safety_text(self) -> str:
        return ",".join(self.safety)

    def sub(self, name: str) -> Sub | None:
        for item in self.subs:
            if item.name == name:
                return item
        return None

    def resolve_sub(self, raw: str) -> str:
        """子命令归一化：空 → 默认；别名 → canonical；否则原样返回（由调用方报错）。"""
        text = str(raw or "").strip().lower()
        if not text:
            return self.default_sub
        if self.sub(text) is not None:
            return text
        return self.aliases.get(text, text)

    def subs_text(self, limit: int = 14) -> str:
        names = list(self.sub_names)
        head = "/".join(names[:limit])
        return head + (f" …+{len(names) - limit}" if len(names) > limit else "")

    def doc_line(self) -> str:
        """help 明细行（一行一个 action）。"""
        return f"{self.name}（{self.args}）— {self.when}"

    def validate(self) -> list[str]:
        """返回该 Spec 自身的问题清单（空 = 合规）。"""
        problems: list[str] = []
        if not NAME_RE.match(self.name):
            problems.append(f"{self.name}: action 名不合法（小写 2~12 位）")
        if not self.subs:
            problems.append(f"{self.name}: subs 为空")
        names = [sub.name for sub in self.subs]
        if len(set(names)) != len(names):
            dup = sorted({name for name in names if names.count(name) > 1})
            problems.append(f"{self.name}: 子命令重复 {dup}")
        for sub in self.subs:
            problems.extend(f"{self.name}.{item}" for item in sub.validate_args())
        if not self.when.strip():
            problems.append(f"{self.name}: when 为空")
        if len(self.when) > 40:
            problems.append(f"{self.name}: when 超过 40 字（{len(self.when)}）")
        if not self.args.strip():
            problems.append(f"{self.name}: args 为空")
        if len(self.args) > 90:
            problems.append(f"{self.name}: args 超过 90 字（{len(self.args)}）")
        if self.cost not in COSTS:
            problems.append(f"{self.name}: cost 非法 {self.cost!r}（应为 {COSTS}）")
        for tag in self.safety:
            if tag not in SAFETY_TAGS:
                problems.append(f"{self.name}: 未知安全标签 {tag!r}")
        problems.extend(self._validate_example())
        problems.extend(self._validate_keywords())
        if not self.module:
            problems.append(f"{self.name}: module 为空")
        return problems

    def _validate_example(self) -> list[str]:
        problems: list[str] = []
        try:
            example = json.loads(self.example)
        except (ValueError, TypeError):
            return [f"{self.name}: example 不是合法 JSON"]
        if not isinstance(example, dict):
            return [f"{self.name}: example 必须是 JSON 对象"]
        if example.get("action") != self.name:
            problems.append(f"{self.name}: example 的 action 字段必须是 {self.name}")
        if len(self.example) > 150:
            problems.append(f"{self.name}: example 超过 150 字符（{len(self.example)}）")
        return problems

    def _validate_keywords(self) -> list[str]:
        problems: list[str] = []
        if not self.keywords:
            return [f"{self.name}: keywords 为空"]
        if len(self.keywords) < 5:
            problems.append(f"{self.name}: keywords 太少（{len(self.keywords)} < 5）")
        for word, weight in self.keywords.items():
            if not str(word).strip():
                problems.append(f"{self.name}: 空关键词")
            elif len(str(word)) < 2:
                problems.append(f"{self.name}: 关键词过短 {word!r}（易误命中）")
            if not isinstance(weight, int) or weight not in (1, 2, 3):
                problems.append(f"{self.name}: 关键词 {word!r} 权重 {weight!r} 非法（1/2/3）")
        if not any(int(weight) >= 3 for weight in self.keywords.values() if isinstance(weight, int)):
            problems.append(f"{self.name}: 至少需要 1 个强证据关键词（权重 3）")
        return problems


class Registry:
    """能力注册表：加载家族模块、生成派生视图、统一分发与自检。"""

    def __init__(self) -> None:
        self.specs: dict[str, Spec] = {}
        self.handlers: dict[str, Handler] = {}
        self.missing: list[str] = []
        self.errors: list[str] = []
        self._dispatcher: Callable[[str, str, dict[str, Any], int], dict[str, Any]] | None = None

    # ---- 装配 -------------------------------------------------------------
    def load(self, module_names: Sequence[str], *, package: str | None = None) -> None:
        """按短名导入家族模块（缺模块只记录，不炸；便于分批落地与自检）。"""
        prefix = package or __package__ or "dah.kit"
        for short in module_names:
            dotted = f"{prefix}.{short}"
            try:
                module = importlib.import_module(dotted)
            except Exception as exc:  # noqa: BLE001 - 装配期任何异常都记下来，不阻断其它家族
                self.missing.append(f"{short}（{type(exc).__name__}: {exc}）")
                continue
            spec = getattr(module, "SPEC", None)
            handler = getattr(module, getattr(spec, "handler", "run") if spec else "run", None)
            if not isinstance(spec, Spec):
                self.errors.append(f"{short}: 缺模块级 SPEC: Spec")
                continue
            if not callable(handler):
                self.errors.append(f"{short}: 缺可调用的 run(sub, task, params, budget)")
                continue
            self.add(spec, handler)  # type: ignore[arg-type]

    def add(self, spec: Spec, handler: Handler) -> None:
        if spec.name in self.specs:
            raise ValueError(f"action 重复注册：{spec.name}")
        self.specs[spec.name] = spec
        self.handlers[spec.name] = handler

    # ---- 派生视图（schema/help/路由/capability 都从这里取，避免漂移）------
    def names(self) -> tuple[str, ...]:
        return tuple(self.specs)

    def keywords(self) -> dict[str, dict[str, int]]:
        return {name: dict(spec.keywords) for name, spec in self.specs.items()}

    def docs(self) -> dict[str, dict[str, str]]:
        return {
            name: {"args": spec.args, "when": spec.when, "example": spec.example}
            for name, spec in self.specs.items()
        }

    def sub_params(self, action: str, sub: str) -> tuple[str, ...]:
        """某个家族 + 子命令**声明的参数名**（供「参数名打错」的诚实提示用）。

        sub 会先做别名归一化；找不到就回空元组（宁可漏报，也不误报）。
        """
        spec = self.specs.get(action)
        if spec is None:
            return ()
        resolved = spec.resolve_sub(str(sub or "").strip().lower())
        item = spec.sub(resolved)
        return item.param_names if item is not None else ()

    def groups(self, layout: Sequence[tuple[str, Sequence[str]]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """按给定布局分组，未列出的 action 自动落到「其他」（不漏项）。"""
        covered: set[str] = set()
        out: list[tuple[str, tuple[str, ...]]] = []
        for title, members in layout:
            present = tuple(name for name in members if name in self.specs and name not in covered)
            if present:
                covered.update(present)
                out.append((title, present))
        rest = tuple(name for name in self.specs if name not in covered)
        if rest:
            out.append(("其他", rest))
        return tuple(out)

    def validate(self) -> list[str]:
        problems: list[str] = list(self.errors)
        for spec in self.specs.values():
            problems.extend(spec.validate())
        problems.extend(self._cross_validate())
        return problems

    def _cross_validate(self) -> list[str]:
        """跨家族检查：同权重关键词撞车会让路由不稳定，属于必须修的歧义源。"""
        problems: list[str] = []
        seen: dict[tuple[str, int], str] = {}
        for name, spec in self.specs.items():
            for word, weight in spec.keywords.items():
                key = (str(word).lower(), int(weight))
                other = seen.get(key)
                if other and other != name:
                    problems.append(f"关键词撞车：{word!r}(权重 {weight}) 同时属于 {other} 与 {name}")
                else:
                    seen[key] = name
        return problems

    def warnings(self) -> list[str]:
        """非致命的提示（同类弱关键词跨家族复用等）。"""
        problems: list[str] = []
        for short in self.missing:
            problems.append(f"家族模块未落地：{short}")
        return problems

    def stats(self) -> dict[str, Any]:
        return {
            "families": len(self.specs),
            "subs": sum(len(spec.subs) for spec in self.specs.values()),
            "keywords": sum(len(spec.keywords) for spec in self.specs.values()),
            "missing": list(self.missing),
            "costs": {cost: sum(1 for spec in self.specs.values() if spec.cost == cost) for cost in COSTS},
            "safety": {
                tag: sorted(name for name, spec in self.specs.items() if tag in spec.safety)
                for tag in sorted(SAFETY_TAGS)
                if any(tag in spec.safety for spec in self.specs.values())
            },
        }

    def capability_lines(self, *, limit: int = 12, width: int = 52) -> list[str]:
        """capability 报告用的紧凑清单（一行一个家族，受 budget 裁剪）。

        第 47 轮修：原来只按**注册顺序**取前 limit 个，砍掉的恰好是
        `doc`（Office 文档）/`media`（图片）/`report`（报告）/`store`（键值）/`flow`（流水线）
        —— 这些是"没有替代品"的家族，而 `file/text/data` 这类是基本盘。
        模型只看到「另有 5 个家族」这句模糊话，会误判"DAH 干不了 Office/图片"，
        于是根本不调 doc/media。而且 handler 把 limit 写死成 6，预算调大也不多显示。

        修法：**家族名全量一行常驻**（便宜、保证可发现），只有详细描述受 limit 裁剪。
        """
        names = list(self.specs)
        lines: list[str] = []
        if names:
            lines.append(
                f"全部 {len(names)} 个家族：" + "/".join(names)
                + "（任一家族的子命令/参数用 dah_help query=<家族名>）"
            )
        for name, spec in list(self.specs.items())[:limit]:
            text = f"{name}：{spec.when}（{spec.subs_text(8)}）"
            lines.append(text if len(text) <= width + 20 else text[: width + 19] + "…")
        hidden = len(names) - limit
        if hidden > 0:
            lines.append(f"（以上只展开了 {limit} 个家族的细节；其余 {hidden} 个见上面那行家族名）")
        return lines

    # ---- 分发 -------------------------------------------------------------
    def set_dispatcher(self, fn: Callable[[str, str, dict[str, Any], int], dict[str, Any]]) -> None:
        """把 toolgroup 的「执行但不落盘」入口注入内核，供 flow 家族组合调用。"""
        self._dispatcher = fn

    def get_dispatcher(self) -> Callable[[str, str, dict[str, Any], int], dict[str, Any]] | None:
        return self._dispatcher

    def call(self, name: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
        """统一入口：子命令归一化 → 未知 sub 诚实失败（给近似候选）→ 异常兜底。"""
        spec = self.specs.get(name)
        handler = self.handlers.get(name)
        if spec is None or handler is None:
            close = difflib.get_close_matches(name, list(self.specs), n=3, cutoff=0.4)
            hint = ("、".join(close)) if close else "、".join(list(self.specs)[:6])
            return {
                "ok": False,
                "conclusion": f"没有这个能力家族：{name}",
                "key": [f"可选：{hint}"],
                "evidence": [],
                "next": "用 dah_help 看目录，或只传 task 自动路由",
                "data": {"known": list(self.specs)},
            }
        raw_sub = str((params or {}).get("sub") or "").strip().lower()
        sub = spec.resolve_sub(raw_sub)
        if not sub or sub not in spec.sub_names:
            close = difflib.get_close_matches(sub or raw_sub, list(spec.sub_names), n=3, cutoff=0.4)
            return {
                "ok": False,
                "conclusion": f"{name} 没有子命令 {raw_sub or sub!r}（共 {len(spec.subs)} 个）",
                "key": [
                    f"可用 sub：{spec.subs_text(20)}",
                    *([f"是不是想用：{'、'.join(close)}"] if close else []),
                    *[f"{item.name}：{item.when}" for item in spec.subs[:4]],
                ],
                "evidence": [],
                "next": f'如 {{"action":"{name}","params":{{"sub":"{spec.default_sub}"}}}}；不确定用 dah_help query={name}',
                "data": {"subs": list(spec.sub_names), "given": raw_sub},
            }
        try:
            payload = handler(sub, task, params or {}, budget)
        except Exception as exc:  # noqa: BLE001 - 家族内部异常一律降级成可读失败
            import traceback

            traceback.print_exc()
            return {
                "ok": False,
                "conclusion": f"{name}({sub}) 内部异常 {type(exc).__name__}: {str(exc)[:160]}",
                "key": [],
                "evidence": [],
                "next": "换参数重试；持续失败看 stderr，或用 action=diagnose 分析",
                "data": {"family": name, "sub": sub},
            }
        return normalize_payload(payload, name, sub)


def normalize_payload(payload: Any, name: str, sub: str) -> dict[str, Any]:
    """把家族返回值规范成标准 payload（缺键补空，类型纠正）。"""
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "conclusion": f"{name}({sub}) 返回了非 dict 结果（实现 bug）",
            "key": [],
            "evidence": [],
            "next": "报给维护者：家族 handler 必须返回 payload dict",
            "data": {"type": type(payload).__name__},
        }
    out: dict[str, Any] = {
        "ok": bool(payload.get("ok")),
        "conclusion": str(payload.get("conclusion") or payload.get("summary") or "").strip(),
        "key": [str(item) for item in (payload.get("key") or []) if str(item).strip()],
        "evidence": [str(item) for item in (payload.get("evidence") or []) if str(item).strip()],
        "next": str(payload.get("next") or "").strip(),
        "data": payload.get("data") if isinstance(payload.get("data"), (dict, list)) else {},
    }
    if not out["conclusion"]:
        out["conclusion"] = f"{name}({sub}) 未给出结论（实现 bug）"
        out["ok"] = False
    return out
