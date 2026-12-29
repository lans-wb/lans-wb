"""精确计算（Decimal）：工具组 `calc` action 的确定性内核。

为什么不用 `eval`：把用户串直接丢给 Python 会执行任意代码（`__import__('os')`）。
本模块用**自建 tokenizer + 递归下降解析器**，只认数字、括号、四则、幂、取模、
白名单函数与两个常量；其余一律判语法错误，绝不落到 `eval`/`exec`/`compile`。

数值语义：

- 全程 `decimal.Decimal`（`prec=34`），所以 `0.1 + 0.2 == 0.3` 精确成立；
- `//` 向下取整（与 Python 一致），`%` 取模（`13 % 5 == 3`）；
- **百分号后置**：`12% * 300` 里 `%` 后面不是操作数 → 视为 `/100`，得 `36`；
  `13 % 5` 里 `%` 后面是操作数 → 视为取模，得 `3`。这条规则在 token 层判定，无歧义。

诚实边界：这是精确四则 + 常见函数，**不是符号计算**（`x**2 + 1` 会报「未知名字 x」）；
也没有三角函数/复数/矩阵。表达式的复杂度受 `MAX_EXPR_CHARS` 与指数上限约束，防止一条输入把进程拖死。
"""

from __future__ import annotations

import re
from decimal import (
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any, Callable, Sequence

__all__ = ["evaluate", "evaluate_many", "CalcError"]

#: Decimal 运算精度（34 位，够日常财务/工程口径，且与常见 Decimal 默认一致）。
PRECISION = 34

#: 单条表达式长度上限（防病理输入）。
MAX_EXPR_CHARS = 600

#: 幂指数上限（`2**100000` 会把大整数算到天荒地老）。
MAX_EXPONENT = 10_000

#: `display` 的最大有效数字（`value` 保留完整精度）。
DISPLAY_SIGNIFICANT = 12

#: 结果量级边界（十进制指数）：超出就判超范围，避免 `1e400` 这种无意义结果被当成功。
MAX_ADJUSTED = 30
MIN_ADJUSTED = -30

_NUMBER = re.compile(r"(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_OPERATORS = ("**", "//", "+", "-", "*", "/", "%", "(", ")", ",")


class CalcError(ValueError):
    """计算错误（对外统一转成 `ok=False`，不向调用方抛）。"""


# ---------------------------------------------------------------------------
# 词法
# ---------------------------------------------------------------------------
def _tokenize(text: str) -> list[tuple[str, str]]:
    """把表达式切成 (kind, value)：kind ∈ {num, name, op}。"""
    tokens: list[tuple[str, str]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        match = _NUMBER.match(text, index)
        if match and (char.isdigit() or char == "."):
            raw = match.group(0).replace("_", "")
            try:
                Decimal(raw)
            except InvalidOperation as exc:
                raise CalcError(f"非法数字：{raw}") from exc
            tokens.append(("num", raw))
            index = match.end()
            continue
        match = _NAME.match(text, index)
        if match:
            tokens.append(("name", match.group(0)))
            index = match.end()
            continue
        for operator in _OPERATORS:
            if text.startswith(operator, index):
                tokens.append(("op", operator))
                index += len(operator)
                break
        else:
            raise CalcError(f"不认识的字符：{char!r}（位置 {index}）")
    if not tokens:
        raise CalcError("空表达式")
    return tokens


def _is_value_start(token: tuple[str, str] | None) -> bool:
    """`%` 后面跟的是不是「操作数」——是则为取模，否则为百分号后置。"""
    if token is None:
        return False
    kind, value = token
    return kind in ("num", "name") or (kind == "op" and value == "(")


# ---------------------------------------------------------------------------
# 语法（递归下降，优先级与 Python 一致）
# ---------------------------------------------------------------------------
class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        index = self.pos + offset
        return self.tokens[index] if index < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise CalcError("表达式不完整")
        self.pos += 1
        return token

    def expect(self, value: str) -> None:
        kind, token_value = self.take()
        if kind != "op" or token_value != value:
            raise CalcError(f"缺少 {value!r}")

    # expr := term (('+'|'-') term)*
    def parse(self) -> Decimal:
        value = self.parse_expr()
        if self.peek() is not None:
            kind, token_value = self.peek() or ("", "")
            raise CalcError(f"多余的输入：{token_value!r}")
        return value

    def parse_expr(self) -> Decimal:
        value = self.parse_term()
        while True:
            token = self.peek()
            if token and token[0] == "op" and token[1] in ("+", "-"):
                self.take()
                right = self.parse_term()
                value = value + right if token[1] == "+" else value - right
            else:
                return value

    def parse_term(self) -> Decimal:
        value = self.parse_unary()
        while True:
            token = self.peek()
            if token and token[0] == "op" and token[1] in ("*", "/", "//", "%"):
                self.take()
                right = self.parse_unary()
                value = _apply_binary(token[1], value, right)
            else:
                return value

    def parse_unary(self) -> Decimal:
        token = self.peek()
        if token and token[0] == "op" and token[1] in ("+", "-"):
            self.take()
            value = self.parse_unary()
            return value if token[1] == "+" else -value
        return self.parse_power()

    def parse_power(self) -> Decimal:
        base = self.parse_atom()
        token = self.peek()
        if token and token[0] == "op" and token[1] == "**":
            self.take()
            exponent = self.parse_unary()  # 右结合：2**3**2 == 2**(3**2)
            return _apply_power(base, exponent)
        return base

    def parse_atom(self) -> Decimal:
        token = self.take()
        kind, value = token
        if kind == "num":
            number = Decimal(value)
            # 百分号后置：`12% * 300` → 0.12 * 300
            follow = self.peek()
            if follow == ("op", "%") and not _is_value_start(self.peek(1)):
                self.take()
                return number / Decimal(100)
            return number
        if kind == "name":
            follow = self.peek()
            if follow == ("op", "("):
                return self.parse_call(value)
            constant = _CONSTANTS.get(value.lower())
            if constant is None:
                raise CalcError(f"未知名字：{value}（只支持 pi、e 与白名单函数）")
            return constant
        if kind == "op" and value == "(":
            inner = self.parse_expr()
            self.expect(")")
            return inner
        raise CalcError(f"这里不该出现 {value!r}")

    def parse_call(self, name: str) -> Decimal:
        lowered = name.lower()
        function = _FUNCTIONS.get(lowered)
        if function is None:
            raise CalcError(f"不支持函数：{name}")
        self.expect("(")
        args: list[Decimal] = []
        if self.peek() != ("op", ")"):
            args.append(self.parse_expr())
            while self.peek() == ("op", ","):
                self.take()
                args.append(self.parse_expr())
        self.expect(")")
        try:
            return function(*args)
        except CalcError:
            raise
        except TypeError as exc:
            raise CalcError(f"{name} 参数个数不对") from exc


def _apply_binary(operator: str, left: Decimal, right: Decimal) -> Decimal:
    if operator == "*":
        return left * right
    if operator == "/":
        if right == 0:
            raise CalcError("除以 0")
        return left / right
    if operator == "//":
        if right == 0:
            raise CalcError("整除 0")
        return (left / right).to_integral_value(rounding="ROUND_FLOOR")
    if operator == "%":
        if right == 0:
            raise CalcError("取模 0")
        quotient = (left / right).to_integral_value(rounding="ROUND_FLOOR")
        return left - right * quotient
    raise CalcError(f"不支持的运算符：{operator}")


def _apply_power(base: Decimal, exponent: Decimal) -> Decimal:
    if exponent != exponent.to_integral_value():
        if base <= 0:
            raise CalcError("非整数指数要求底数 > 0")
        return (exponent * base.ln()).exp()
    power = int(exponent)
    if abs(power) > MAX_EXPONENT:
        raise CalcError(f"指数过大（|指数| ≤ {MAX_EXPONENT}）")
    if power < 0 and base == 0:
        raise CalcError("0 的负次幂")
    return base**power


# ---------------------------------------------------------------------------
# 白名单
# ---------------------------------------------------------------------------
def _sqrt(value: Decimal) -> Decimal:
    if value < 0:
        raise CalcError("sqrt 要求非负数")
    return value.sqrt()


def _nroot(degree: int, value: Decimal) -> Decimal:
    if degree <= 0:
        raise CalcError("root 的次数必须为正")
    if value < 0 and degree % 2 == 0:
        raise CalcError("偶数次根要求非负数")
    sign = -1 if value < 0 else 1
    return sign * (abs(value).ln() / Decimal(degree)).exp()


def _round(value: Decimal, digits: Decimal | None = None) -> Decimal:
    places = 0 if digits is None else int(digits)
    quantum = Decimal(1).scaleb(-places)
    return value.quantize(quantum, rounding="ROUND_HALF_UP")


def _log(value: Decimal) -> Decimal:
    if value <= 0:
        raise CalcError("log 要求正数")
    return value.ln()


def _log10(value: Decimal) -> Decimal:
    if value <= 0:
        raise CalcError("log10 要求正数")
    return value.log10()


def _exp(value: Decimal) -> Decimal:
    return value.exp()


def _floor(value: Decimal) -> Decimal:
    return value.to_integral_value(rounding="ROUND_FLOOR")


def _ceil(value: Decimal) -> Decimal:
    return value.to_integral_value(rounding="ROUND_CEILING")


def _variadic_min(*values: Decimal) -> Decimal:
    if not values:
        raise CalcError("min 至少 1 个参数")
    return min(values)


def _variadic_max(*values: Decimal) -> Decimal:
    if not values:
        raise CalcError("max 至少 1 个参数")
    return max(values)


def _variadic_sum(*values: Decimal) -> Decimal:
    if not values:
        raise CalcError("sum 至少 1 个参数")
    total = Decimal(0)
    for value in values:
        total += value
    return total


_FUNCTIONS: dict[str, Callable[..., Decimal]] = {
    "sqrt": _sqrt,
    "abs": abs,
    "round": _round,
    "min": _variadic_min,
    "max": _variadic_max,
    "sum": _variadic_sum,
    "pow": _apply_power,
    "log": _log,
    "log10": _log10,
    "ln": _log,
    "exp": _exp,
    "floor": _floor,
    "ceil": _ceil,
    "root": _nroot,
}

#: 常量（用字符串构造，保证精度不受浮点影响）。
_CONSTANTS: dict[str, Decimal] = {
    "pi": Decimal("3.14159265358979323846264338327950288"),
    "e": Decimal("2.71828182845904523536028747135266250"),
}


# ---------------------------------------------------------------------------
# 展示
# ---------------------------------------------------------------------------
def _plain(value: Decimal) -> str:
    """定点展示，去掉多余的尾零；极小/极大值退回科学计数法。"""
    if value == 0:
        return "0"
    adjusted = value.adjusted()
    if adjusted >= 16 or adjusted <= -10:
        return format(value.normalize(), "E")
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _display(value: Decimal, prec: int | None = None) -> str:
    """展示值：默认最多 12 位有效数字（`value` 字段仍保留完整精度）。"""
    significant = DISPLAY_SIGNIFICANT if prec is None else max(1, min(38, int(prec)))
    if value == 0:
        return "0"
    if value.adjusted() >= 16 or value.adjusted() <= -10:
        text = format(value.normalize(), "E")
        if "E" in text:
            mantissa, exponent = text.split("E")
            mantissa = mantissa.rstrip("0").rstrip(".")
            return f"{mantissa}E{exponent}"
        return text
    quantum = Decimal(1).scaleb(value.adjusted() - significant + 1)
    try:
        rounded = value.quantize(quantum, rounding="ROUND_HALF_UP")
    except InvalidOperation:  # pragma: no cover - 极端精度兜底
        rounded = value
    return _plain(rounded)


def _finite(value: Decimal) -> bool:
    return value.is_finite()


def _in_range(value: Decimal) -> bool:
    """量级检查：`0` 或 `1e-30 … 1e30` 之间才算正常结果。"""
    if value == 0:
        return True
    return MIN_ADJUSTED <= value.adjusted() <= MAX_ADJUSTED


# ---------------------------------------------------------------------------
# 对外 API
# ---------------------------------------------------------------------------
def evaluate(expr: str, *, prec: int | None = None) -> dict[str, Any]:
    """精确计算一条表达式。

    返回 ``{"ok", "expr", "value", "display", "error"}``：`value` 是完整精度的十进制串，
    `display` 是给人看的短形式；任何错误都是 ``ok=False``，**不抛异常**。
    """
    text = str(expr or "").strip()
    if not text:
        return {"ok": False, "expr": text, "value": "", "display": "", "error": "空表达式"}
    if len(text) > MAX_EXPR_CHARS:
        return {
            "ok": False,
            "expr": text[:80] + "…",
            "value": "",
            "display": "",
            "error": f"表达式过长（≤ {MAX_EXPR_CHARS} 字符）",
        }
    try:
        tokens = _tokenize(text)
        with localcontext() as context:
            context.prec = PRECISION
            value = _Parser(tokens).parse()
            context.rounding = "ROUND_HALF_UP"
            if not _finite(value):
                raise CalcError("结果不是有限数（Inf/NaN）")
            if not _in_range(value):
                raise CalcError(f"结果超出范围（1e{MIN_ADJUSTED} … 1e{MAX_ADJUSTED}）")
            return {
                "ok": True,
                "expr": text,
                "value": _plain(value),
                "display": _display(value, prec),
                "error": "",
            }
    except CalcError as exc:
        return {"ok": False, "expr": text, "value": "", "display": "", "error": str(exc)}
    except (DivisionByZero, InvalidOperation, Overflow) as exc:
        return {"ok": False, "expr": text, "value": "", "display": "", "error": f"计算错误：{exc}"}
    except (ValueError, ArithmeticError) as exc:  # pragma: no cover - 兜底
        return {"ok": False, "expr": text, "value": "", "display": "", "error": f"无法计算：{exc}"}


def evaluate_many(
    exprs: Sequence[str],
    *,
    labels: Sequence[str] | None = None,
    prec: int | None = None,
) -> dict[str, Any]:
    """批量计算：逐项结果 + 可加总项之和。"""
    rows: list[dict[str, Any]] = []
    total = Decimal(0)
    succeeded = 0
    failed = 0
    for index, expr in enumerate(exprs or []):
        label = ""
        if labels is not None and index < len(labels):
            label = str(labels[index])
        result = evaluate(expr, prec=prec)
        if result["ok"]:
            try:
                total += Decimal(result["value"])
                succeeded += 1
            except InvalidOperation:  # pragma: no cover - value 已是合法十进制
                failed += 1
                result = {**result, "ok": False, "error": "结果无法加总"}
        else:
            failed += 1
        rows.append(
            {
                "label": label,
                "expr": result["expr"],
                "value": result["value"],
                "display": result["display"],
                "ok": result["ok"],
                "error": result["error"],
            }
        )
    # **一项都没成功时不许给"合计 0"**：`total` 从 Decimal(0) 起手，全失败时它仍是 0，
    # 于是结论写「合计 0」——模型会把这个 0 当成真实合计值（第 55 轮实测）。
    # 无有效项时 sum/sum_display 都给 None，让调用方必须区分"合计 0"与"没有可合计项"。
    has_sum = succeeded > 0
    return {
        "ok": failed == 0 and bool(rows),
        "rows": rows,
        "sum": _plain(total) if has_sum else None,
        "sum_display": _display(total, prec) if has_sum else None,
        "summed": succeeded,
        "failed": failed,
        "note": "" if rows else "没有可计算的表达式",
    }
