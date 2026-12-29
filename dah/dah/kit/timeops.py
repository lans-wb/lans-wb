"""dah/kit/timeops.py — 时间家族：当前时间 / 解析 / 格式化 / 时差 / 加减 / cron / 区间拆分。

为什么单独一族：模型算日期经常错（月末、闰年、星期、时区、工作日），而这类计算是纯确定性
的，交给代码算 100% 可复现。所有函数都支持 `params.now` 覆盖"现在"，因此可测、可回放。

依赖：只用 stdlib（`zoneinfo` 需要 Python 3.9+，本机 3.12/3.15 都有）。
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from typing import Any

from . import result as R
from .spec import Spec, Sub

#: 常用时区（未知时区时提示用）
COMMON_ZONES = ("Asia/Shanghai", "UTC", "Asia/Tokyo", "Europe/London", "America/New_York", "America/Los_Angeles")

#: 支持解析的格式（按优先级）
FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d",
    "%Y%m%d",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%d %H:%M:%S%z",
)

#: 区间拆分上限
MAX_SEGMENTS = 60

SPEC = Spec(
    name="time",
    subs=(
        Sub("now", "当前时间（本地/UTC/指定时区）", "zone?, fmt?"),
        Sub("parse", "解析日期时间字符串/时间戳", "text?, zone?"),
        Sub("format", "格式化与时区转换", "text?, fmt?, from_zone?, zone?"),
        Sub("diff", "两个时间的差值（毫秒/秒/分/时/天/周/工作日）", "text?, other?, unit?"),
        Sub("add", "日期加减（±N 天/周/月/年）", "text?, n?, unit?, zone?"),
        Sub("cron", "cron 表达式解析 + 未来 N 次触发（支持 L/LW/nW/nL/n#k/?）", "expr?, n?, now?"),
        Sub("range", "区间按天/周/月拆分", "text?, other?, unit?"),
    ),
    when="日期时间解析/格式化/时区/时差/加减/cron/区间",
    args="sub?, text?, other?, fmt?, zone?, n?, unit?, expr?, now?",
    example='{"action":"time","params":{"sub":"diff","text":"2024-01-01","other":"2024-03-01","unit":"day"}}',
    keywords={
        "现在几点": 3, "当前时间": 3, "时区": 3, "时间戳": 3, "日期格式": 3,
        "格式化日期": 3, "解析日期": 3, "相差几天": 3, "几天后": 3, "日期加减": 3,
        "cron3": 1, "定时表达式": 3, "周几": 3, "工作日": 3, "闰年": 2,
        # 排期类说法（第 31 轮实测：原来「每月最后一个工作日」「每 15 分钟」根本路由不到 time，
        # 会落到 help/recall 上，等于模型问了个它答得了的问题却没用上它）
        "定时": 3, "排期": 3, "cron": 3, "每隔": 2, "每月": 2, "每周": 2, "每天": 2,
        "最后一个工作日": 3, "每月最后": 3, "第几个周": 2, "提醒": 2,
    },
    module=__name__,
    cost="fast",
    notes="所有子命令支持 params.now 固定当前时间；zoneinfo 时区；cron 支持 L(月末)/LW(末工作日)/nW(最近工作日)/nL(最后周n)/n#k(第k个周n)/?，日与周同时限定时按标准 cron 取 OR；没传 sub 时会把「每月最后一个工作日 9 点」这类排期说法自动翻成 cron",
)


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------
def _tz(name: str) -> tuple[Any, str]:
    """取时区对象：空=本地；'UTC'/'local'；IANA 名称。"""
    text = str(name or "").strip()
    if not text or text.lower() in ("local", "本地"):
        return dt.datetime.now().astimezone().tzinfo, ""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text), ""
    except Exception:  # noqa: BLE001 - 未知时区如实报
        return None, f"未知时区：{text}（可用：{'、'.join(COMMON_ZONES)}）"


def _now(params: dict[str, Any], zone_name: str = "") -> tuple[dt.datetime, str]:
    """取"现在"：params.now 覆盖（可复现），否则真当前时间。"""
    tzinfo, error = _tz(zone_name or str(params.get("zone") or ""))
    if error:
        return dt.datetime.now(), error
    raw = str(params.get("now") or "").strip()
    if raw:
        parsed, why = _parse_any(raw, tzinfo)
        if parsed is None:
            return dt.datetime.now(tzinfo), why
        return parsed, ""
    return dt.datetime.now(tzinfo), ""


def _parse_any(text: str, tzinfo: Any = None) -> tuple[dt.datetime | None, str]:
    """解析时间：ISO / 常见格式 / 秒或毫秒时间戳。"""
    raw = str(text or "").strip()
    if not raw:
        return None, "缺少时间文本"
    if re.fullmatch(r"\d{13}", raw):
        return dt.datetime.fromtimestamp(int(raw) / 1000, tz=tzinfo), ""
    if re.fullmatch(r"\d{10}", raw):
        return dt.datetime.fromtimestamp(int(raw), tz=tzinfo), ""
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if tzinfo and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tzinfo)
        return parsed, ""
    except ValueError:
        pass
    for fmt in FORMATS:
        try:
            parsed = dt.datetime.strptime(raw, fmt)
            if tzinfo and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tzinfo)
            return parsed, ""
        except ValueError:
            continue
    return None, f"解析失败：{raw[:40]!r}（支持 ISO/常见格式/10 位秒/13 位毫秒时间戳）"


def _stamp(value: dt.datetime, fmt: str = "") -> str:
    if fmt:
        try:
            return value.strftime(fmt)
        except ValueError as exc:
            return f"{value.isoformat()}（格式错误：{exc}）"
    return value.strftime("%Y-%m-%d %H:%M:%S%z")


def _weekday_cn(value: dt.datetime) -> str:
    return "周" + "一二三四五六日"[value.weekday()]


# ---------------------------------------------------------------------------
# cron
# ---------------------------------------------------------------------------
FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
MONTH_NAMES = {name: index for index, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
DOW_NAMES = {name: index for index, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}

#: 扩展语法一句话说明（错误提示与 help 共用同一份文本，避免两处说法不一致）
CRON_EXT_HINT = (
    "日字段可写 L（当月最后一天）/ LW（当月最后一个工作日）/ nW（离 n 号最近的工作日）；"
    "周字段可写 nL（当月最后一个周 n）/ n#k（当月第 k 个周 n）；? 等同 *"
)


def _cron_names(field: str, index: int) -> str:
    """把 jan/mon 之类的名字换成数字（周字段 7 等价周日，由 `_cron_field` 收口）。"""
    names = MONTH_NAMES if index == 3 else (DOW_NAMES if index == 4 else {})
    for name, value in names.items():
        field = field.replace(name, str(value))
    return field


def _cron_field(text: str, index: int) -> tuple[set[int] | None, str]:
    """解析单个 cron 字段 → 允许值集合（`L`/`W`/`#` 这类按月解析的写法不在这里处理）。"""
    low, high = FIELD_RANGES[index]
    field = _cron_names(str(text or "").strip().lower(), index)
    if not field:
        return None, "cron 字段为空"
    if any(char in field for char in "lw#?"):
        return None, f"cron 字段 {text!r} 含扩展写法，只能用在对的字段上（{CRON_EXT_HINT}）"
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, _, raw_step = part.partition("/")
            try:
                step = int(raw_step)
            except ValueError:
                return None, f"cron 步长非法：{part!r}"
            part = base or "*"
        if part == "*":
            start, end = low, high
        elif "-" in part:
            raw_start, _, raw_end = part.partition("-")
            try:
                start, end = int(raw_start), int(raw_end)
            except ValueError:
                return None, f"cron 区间非法：{part!r}"
        else:
            try:
                start = int(part)
            except ValueError:
                return None, f"cron 值非法：{part!r}"
            end = high if step > 1 else start
        if start < low or end > (high + 1 if index == 4 else high) or start > end:
            # 周字段允许 7（老写法等价周日）；这里先放过，循环结束后统一归一成 0
            hint = f"{low}~{high}（7 也等价周日）" if index == 4 else f"{low}~{high}"
            return None, f"cron 超出范围：{part!r}（{hint}）"
        values.update(range(start, end + 1, max(1, step)))
    if index == 4 and 7 in values:  # 7 等价周日
        values.discard(7)
        values.add(0)
    return values or None, ""


def _month_length(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _nearest_weekday(year: int, month: int, day: int) -> int:
    """离 day 号最近的工作日（Quartz 的 `nW`）；超出月末按月末算。

    规则（Quartz 文档）：落在周六就取前一天（若跨月则取周一），落在周日就取后一天
    （若跨月则取周五）。月初/月末的"跨月"处理正是这里容易写错的地方。
    """
    length = _month_length(year, month)
    target = max(1, min(day, length))
    weekday = dt.date(year, month, target).weekday()  # 0=周一
    if weekday < 5:
        return target
    if weekday == 5:  # 周六
        return target - 1 if target - 1 >= 1 else target + 2
    return target + 1 if target + 1 <= length else target - 2  # 周日


def _last_weekday(year: int, month: int) -> int:
    """当月最后一个工作日（Quartz 的 `LW`）。"""
    length = _month_length(year, month)
    weekday = dt.date(year, month, length).weekday()
    if weekday < 5:
        return length
    return length - 1 if weekday == 5 else length - 2


def _day_of_month_days(field: str, year: int, month: int) -> tuple[set[int] | None, bool, str]:
    """日字段在该月允许的日期集合（None=不限定）+「是否受限」（日/周 OR 语义要用）。"""
    text = _cron_names(str(field or "").strip().lower(), 2)
    if text in ("*", "?"):
        return None, False, ""
    length = _month_length(year, month)
    days: set[int] = set()
    residual: list[str] = []
    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if token == "l":
            days.add(length)
        elif token == "lw":
            days.add(_last_weekday(year, month))
        elif token.endswith("w") and token[:-1].isdigit():
            days.add(_nearest_weekday(year, month, int(token[:-1])))
        else:
            residual.append(token)
    if residual:
        values, why = _cron_field(",".join(residual), 2)
        if values is None:
            return None, True, why
        days.update(values)
    return days, not text.startswith("*"), ""


def _day_of_week_days(field: str, year: int, month: int) -> tuple[set[int] | None, bool, str]:
    """周字段在该月允许的**日期**集合（None=不限定）。支持 nL / n#k。"""
    text = _cron_names(str(field or "").strip().lower(), 4)
    if text in ("*", "?"):
        return None, False, ""
    length = _month_length(year, month)
    days: set[int] = set()
    residual: list[str] = []

    def cron_dow(day: int) -> int:
        return (dt.date(year, month, day).weekday() + 1) % 7

    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if "#" in token:
            raw_dow, _, raw_kth = token.partition("#")
            if not raw_dow.isdigit() or not raw_kth.isdigit():
                return None, True, (f"cron 第 k 个周 x 写法非法：{token!r}"
                                    "（形如 3#2=当月第 2 个周三）")
            dow, kth = int(raw_dow), int(raw_kth)
            if not 0 <= dow <= 6 or not 1 <= kth <= 5:
                return None, True, f"cron n#k 超范围：{token!r}（周 0~6，k 1~5）"
            seen = 0
            for day in range(1, length + 1):
                if cron_dow(day) == dow:
                    seen += 1
                    if seen == kth:
                        days.add(day)
                        break
        elif token.endswith("l"):
            raw_dow = token[:-1]
            if not raw_dow.isdigit():
                return None, True, (f"周字段的 L 必须带星期数字：{token!r}"
                                    "（如 5L=当月最后一个周五；单独的 L 只在日字段表示月末）")
            dow = int(raw_dow)
            if not 0 <= dow <= 6:
                return None, True, f"cron nL 超范围：{token!r}（周 0~6）"
            for day in range(length, 0, -1):
                if cron_dow(day) == dow:
                    days.add(day)
                    break
        else:
            residual.append(token)
    if residual:
        values, why = _cron_field(",".join(residual), 4)
        if values is None:
            return None, True, why
        for day in range(1, length + 1):
            if cron_dow(day) in values:
                days.add(day)
    return days, not text.startswith("*"), ""


def cron_next(expr: str, after: dt.datetime, count: int = 5) -> tuple[list[dt.datetime], str]:
    """计算未来 N 次触发（分钟粒度，最多扫 366 天）。

    语义按标准 cron（Vixie/ISC）：**日与周同时受限时取 OR**（满足其一即触发），
    只要有一边是 `*`/`?` 就取另一边。Quartz 用 `?` 明确"这一边不限定"，这里同样接受。
    """
    fields = str(expr or "").split()
    if len(fields) != 5:
        return [], f"cron 需要 5 段（分 时 日 月 周），收到 {len(fields)} 段"
    static: list[set[int]] = []
    for index in (0, 1, 3):
        values, why = _cron_field(fields[index], index)
        if values is None:
            return [], why
        static.append(values)
    minutes, hours, months = static
    dom_field, dow_field = fields[2], fields[4]
    # 每月只解析一次日/周（扩展写法依赖当月天数与星期分布）
    monthly: dict[tuple[int, int], tuple[set[int] | None, bool, set[int] | None, bool, str]] = {}
    moment = (after + dt.timedelta(minutes=1)).replace(second=0, microsecond=0)
    hits: list[dt.datetime] = []
    limit = 366 * 24 * 60
    for _ in range(limit):
        key = (moment.year, moment.month)
        resolved = monthly.get(key)
        if resolved is None:
            dom_days, dom_restricted, why = _day_of_month_days(dom_field, moment.year, moment.month)
            if dom_days is None and why:
                return [], why
            dow_days, dow_restricted, why = _day_of_week_days(dow_field, moment.year, moment.month)
            if dow_days is None and why:
                return [], why
            resolved = (dom_days, dom_restricted, dow_days, dow_restricted, "")
            monthly[key] = resolved
        dom_days, dom_restricted, dow_days, dow_restricted, _why = resolved
        dom_ok = True if dom_days is None else moment.day in dom_days
        dow_ok = True if dow_days is None else moment.day in dow_days
        # 标准 cron：两边都受限时取 OR；否则取 AND（不受限的一边恒真）
        day_ok = (dom_ok or dow_ok) if (dom_restricted and dow_restricted) else (dom_ok and dow_ok)
        if (
            day_ok
            and moment.month in months
            and moment.hour in hours
            and moment.minute in minutes
        ):
            hits.append(moment)
            if len(hits) >= count:
                break
        moment += dt.timedelta(minutes=1)
    if not hits:
        return [], ("未来一年内没有匹配时间（检查日期与星期是否互斥；"
                    f"或用扩展写法：{CRON_EXT_HINT}）")
    return hits, ""


#: 中文星期字 → cron 星期编号（0=周日）
_DOW_CHARS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0,
              "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 0}

#: 「没写时刻时」的默认时间（会写进说明里，不偷偷假设）
DEFAULT_HOUR = 9


#: 「第 N 个周 X」里的 N：中文数字与阿拉伯数字都要认（实测「第三个周三」是中文）
_KTH_CHARS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}


def _kth_value(text: str) -> int:
    return _KTH_CHARS.get(str(text or "").strip(), 0)


def _schedule_time(text: str) -> tuple[int, int, str]:
    """从中文描述里取"几点几分"（处理上午/下午/晚上/中午/凌晨）；取不到用默认 09:00。"""
    match = re.search(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2})?\s*分?", text)
    if not match:
        return DEFAULT_HOUR, 0, f"未写时刻，按 {DEFAULT_HOUR:02d}:00"
    hour = int(match.group(1))
    minute = int(match.group(2)) if match.group(2) else 0
    if "半" in text[match.end():match.end() + 1]:
        minute = 30
    # 中文的"下午/晚上"必须换算，否则「下午 6 点」会变成 06:00（实测踩到过）
    before = text[:match.start()]
    marker = ""
    for word, shift in (("凌晨", 0), ("早上", 0), ("上午", 0), ("中午", 12),
                        ("下午", 12), ("傍晚", 12), ("晚上", 12), ("夜里", 12)):
        if word in before[-6:]:
            marker = word
            if shift and hour < 12:
                hour += shift
            break
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        return DEFAULT_HOUR, 0, f"时刻越界（{hour}:{minute}），按 {DEFAULT_HOUR:02d}:00"
    label = f"{marker}{hour:02d}:{minute:02d}" if marker else f"时刻 {hour:02d}:{minute:02d}"
    return hour, minute, label


def schedule_from_text(text: str) -> tuple[str, str]:
    """把中文排期描述翻成 5 段 cron：返回 (表达式, 推断说明)；认不出返回 ("", "")。

    为什么要有这一层（第 31 轮实测）：路由只到 action 级，`time` 的默认子命令是 `now`，
    于是「每月最后一个工作日 9 点提醒我」会返回"当前时间"——**看起来成功，其实答偏了**。
    这比报错更糟，所以要有一层确定性的翻译：能翻就翻（并写明推断依据），翻不了就诚实失败
    并把可用模板给出去。

    只做**确定性**映射（不做模糊猜测）：认不出具体规则时返回空，交给 `_cron` 的失败提示。
    """
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return "", ""
    hour, minute, time_note = _schedule_time(raw)
    prefix = f"{minute} {hour}"
    # 季度类：5 段 cron 表达不了"每季度"，但能表达"季末那三个月"（3/6/9/12）
    months = "*"
    if re.search(r"季度末|季末|季底", raw):
        months = "3,6,9,12"
    elif re.search(r"季度初|季初", raw):
        months = "1,4,7,10"
    quarter_note = {"3,6,9,12": "（按季末 3/6/9/12 月）", "1,4,7,10": "（按季初 1/4/7/10 月）"}.get(months, "")

    # 1) 间隔类：每 N 分钟 / 每 N 小时 / 每小时
    match = re.search(r"每隔?\s*(\d{1,2})\s*分钟", raw)
    if match and 1 <= int(match.group(1)) <= 59:
        return f"*/{int(match.group(1))} * * * *", f"按「每 {match.group(1)} 分钟」"
    match = re.search(r"每隔?\s*(\d{1,2})\s*小时", raw)
    if match and 1 <= int(match.group(1)) <= 23:
        return f"0 */{int(match.group(1))} * * *", f"按「每 {match.group(1)} 小时」"
    if re.search(r"每\s*小时", raw):
        return "0 * * * *", "按「每小时整点」"

    # 2) 每月最后（一个）工作日 / 最后一天 — 必须排在"每月 N 号"之前
    if re.search(r"每月.{0,4}最后.{0,2}(个)?工作日", raw) or re.search(r"月末.{0,2}工作日", raw):
        return f"{prefix} LW * *", f"按「每月最后一个工作日 {time_note}」"
    if re.search(r"每月.{0,4}最后.{0,2}(一)?[天日]", raw) or re.search(r"月末|月终", raw):
        return f"{prefix} L * *", f"按「每月最后一天 {time_note}」"

    # 3) 每月/每季 最后一个周 X
    match = re.search(r"(?:每月|每季|季度末|季末)?.{0,4}最后.{0,2}(?:一)?\s*(?:个)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天1-7])", raw)
    if match:
        char = match.group(1)
        scope_label = "每季" if months != "*" else "每月"
        return (f"{prefix} {months} * {_DOW_CHARS[char]}L",
                f"按「{scope_label}最后一个周{char} {time_note}」{quarter_note}")

    # 4) 每月第 K 个周 X（含季度口径；K 支持中文数字「三」与阿拉伯「3」）
    match = re.search(r".{0,4}第\s*([1-5一二三四五])\s*(?:个)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天1-7])", raw)
    if match:
        kth, char = _kth_value(match.group(1)), match.group(2)
        scope = "每月"
        if months != "*":
            scope = "每季"
        caveat = ""
        if "下个月" in raw:
            # 5 段 cron 没有"仅下个月"的概念：按每月给，并明确说明，别让模型以为精确
            caveat = "（表达式是每月口径；只要下个月的话请自行筛掉多余的）"
        return (f"{prefix} {months} * {_DOW_CHARS[char]}#{kth}",
                f"按「{scope}第 {kth} 个周{char} {time_note}」{quarter_note}{caveat}")

    # 5) 每月/每季 N 号
    match = re.search(r"(?:每月|每季|季度初|季度末|季初|季末)\s*(\d{1,2})\s*[号日]", raw)
    if match and 1 <= int(match.group(1)) <= 31:
        day = int(match.group(1))
        scope_label = "每季" if months != "*" else "每月"
        return (f"{prefix} {day} {months} *",
                f"按「{scope_label} {day} 号 {time_note}」{quarter_note}")

    # 6) 工作日（每工作日 / 每个工作日 / 周一到周五）
    if re.search(r"工作日", raw):
        return f"{prefix} * * 1-5", f"按「工作日 {time_note}」"

    # 7) 每周 X（含"每周一三五"这种多选）
    match = re.search(r"每\s*(?:个)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天1-7](?:\s*[、,和及]?\s*[一二三四五六日天1-7])*)", raw)
    if match:
        chars = re.findall(r"[一二三四五六日天1-7]", match.group(1))
        values = sorted({_DOW_CHARS[char] for char in chars})
        if values:
            return f"{prefix} * * {','.join(str(value) for value in values)}", \
                   f"按「每周{'、'.join(chars)} {time_note}」"

    # 8) 每天 / 每日
    if re.search(r"每天|每日|天天", raw):
        return f"{prefix} * * *", f"按「每天 {time_note}」"

    return "", ""


#: 排期意图的**模式**判据（关键词表答不了「每 N 分钟」这类带数字的说法）
_SCHEDULE_PATTERNS = (
    r"每隔?\s*\d{1,2}\s*(?:分钟|小时)",
    r"每\s*小时",
    r"每月|每周|每天|每日",
    r"第\s*[1-5一二三四五]\s*(?:个)?\s*(?:周|星期|礼拜)",
    r"最后.{0,2}(?:个)?\s*(?:工作日|[一二三四五六日天])",
    r"季度|工作日",
    r"\d{1,2}\s*[:：点时].{0,4}每",
)


def schedule_signal(text: str) -> int:
    """判断一段文本有没有"排期"意图（给路由器加分用）：命中返回 3，否则 0。

    为什么不能只靠关键词表：「每 15 分钟」「第 3 个周三」这类说法带数字，
    没法枚举成字面关键词；而"分钟/周"这种单字又太泛（「差几分钟」不是排期）。
    这里用模式匹配，宁可漏（返回 0，退回原路由），不要误伤。
    """
    raw = str(text or "").strip()
    if not raw:
        return 0
    for pattern in _SCHEDULE_PATTERNS:
        if re.search(pattern, raw):
            return 3
    return 0


def _schedule_payload(expr: str, note: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """把「自然语言排期」的推断结果跑成未来 N 次触发（并显式写出推断依据）。"""
    count = R.env_int(params, "n", 3, minimum=1, maximum=20)
    base, why = _now(params)
    if why:
        return R.fail(why, next_="now 用可解析的时间或去掉")
    hits, error = cron_next(expr, base, count)
    if error:
        return R.fail(f"从任务文本推断出 {expr}，但算不出触发时间：{error}",
                      next_='直接把表达式写全：{"sub":"cron","expr":"0 9 LW * *"}',
                      key=[f"推断：{note}", f"expr={expr}"])
    key = [f"推断：{note}", f"expr={expr}"] + [
        f"{index}. {_stamp(hit)}（{_weekday_cn(hit)}）" for index, hit in enumerate(hits, 1)
    ]
    return R.ok(f"按任务文本推断排期 {expr}，未来 {len(hits)} 次触发", key=key,
                next_='表达式不对就直接传 expr（如 0 9 L * * / 0 9 * * 5L）覆盖推断',
                data={"expr": expr, "inferred": True, "basis": note,
                      "next": [hit.isoformat() for hit in hits]})


def _now_cmd(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    # 排期意图兜底：路由只到 action 级，排期类任务会落到默认子命令 now 上。
    # 不处理的话会返回"当前时间"——看起来成功其实答偏了（第 31 轮实测的真实缺口）。
    if not str(params.get("sub") or "").strip() and not str(params.get("expr") or "").strip():
        expr, note = schedule_from_text(task)
        if expr:
            return _schedule_payload(expr, note, params, budget)
    zone = str(params.get("zone") or "").strip()
    fmt = str(params.get("fmt") or params.get("format") or "").strip()
    moment, why = _now(params, zone)
    if why:
        return R.fail(why, next_="zone 用 IANA 名称，如 Asia/Shanghai")
    local = dt.datetime.now().astimezone()
    key = [
        f"本地：{_stamp(local)}（{_weekday_cn(local)}，UTC{local.strftime('%z')}）",
        f"UTC：{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}",
        f"时间戳：{int(local.timestamp())} 秒 / {int(local.timestamp() * 1000)} 毫秒",
    ]
    if zone:
        key.insert(0, f"{zone}：{_stamp(moment)}（{_weekday_cn(moment)}）")
    if fmt:
        key.append(f"格式化（{fmt}）：{_stamp(moment, fmt)}")
    return R.ok(f"当前时间 {_stamp(moment)}（{_weekday_cn(moment)}）", key=key,
                data={"local": local.isoformat(), "utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "epoch": int(local.timestamp()), "weekday": _weekday_cn(local)})


def _parse_cmd(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = R.env_text(params, "text", "value", "date", default=task)
    zone = str(params.get("zone") or "").strip()
    tzinfo, why_zone = _tz(zone)
    if why_zone:
        return R.fail(why_zone, next_="zone 用 IANA 名称")
    moment, why = _parse_any(text, tzinfo)
    if moment is None:
        return R.fail(why, next_='如 {"sub":"parse","text":"2024-03-01 12:30"}')
    key = [
        f"ISO：{moment.isoformat()}",
        f"本地口径：{_stamp(moment)}（{_weekday_cn(moment)}）",
        f"时间戳：{int(moment.timestamp())}",
        f"年份：{moment.year}　季度：Q{(moment.month - 1) // 3 + 1}　年内第 {moment.timetuple().tm_yday} 天",
    ]
    return R.ok(f"解析成功：{_stamp(moment)}（{_weekday_cn(moment)}）", key=key,
                data={"iso": moment.isoformat(), "epoch": int(moment.timestamp()),
                      "weekday": _weekday_cn(moment), "year": moment.year, "month": moment.month, "day": moment.day})


def _format_cmd(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = R.env_text(params, "text", "value", "date", default=task)
    fmt = str(params.get("fmt") or params.get("format") or "%Y-%m-%d %H:%M:%S").strip()
    from_zone, why_from = _tz(str(params.get("from_zone") or ""))
    if why_from:
        return R.fail(why_from, next_="from_zone 用 IANA 名称")
    target_zone, why_to = _tz(str(params.get("zone") or ""))
    if why_to:
        return R.fail(why_to, next_="zone 用 IANA 名称")
    moment, why = _parse_any(text, from_zone)
    if moment is None:
        return R.fail(why, next_='如 {"sub":"format","text":"2024-03-01","fmt":"%Y年%m月%d日"}')
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=from_zone)
    converted = moment.astimezone(target_zone)
    try:
        rendered = converted.strftime(fmt)
    except ValueError as exc:
        return R.fail(f"格式串非法：{exc}", next_="用 %Y-%m-%d %H:%M:%S 这类 strftime 格式")
    key = [f"格式化：{rendered}", f"ISO：{converted.isoformat()}",
           f"原始时区时间：{_stamp(moment)}"]
    return R.ok(f"格式化结果：{rendered}", key=key,
                data={"formatted": rendered, "iso": converted.isoformat(), "epoch": int(converted.timestamp())})


UNITS = {
    "ms": ("毫秒", 1 / 1000), "millisecond": ("毫秒", 1 / 1000),
    "s": ("秒", 1), "sec": ("秒", 1), "second": ("秒", 1),
    "min": ("分钟", 60), "minute": ("分钟", 60),
    "h": ("小时", 3600), "hour": ("小时", 3600),
    "d": ("天", 86400), "day": ("天", 86400),
    "w": ("周", 604800), "week": ("周", 604800),
    "秒": ("秒", 1), "分钟": ("分钟", 60), "小时": ("小时", 3600), "天": ("天", 86400), "周": ("周", 604800),
}


def _diff(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    first_text = R.env_text(params, "text", "from", "date", default=task)
    second_text = R.env_text(params, "other", "to", "end", default="")
    if not second_text:
        second_text = str(params.get("now") or "")
        if not second_text:
            return R.fail("diff 需要 text（起点）与 other（终点）",
                          next_='如 {"sub":"diff","text":"2024-01-01","other":"2024-03-01"}')
    start, why_start = _parse_any(first_text, _tz(str(params.get("from_zone") or ""))[0])
    if start is None:
        return R.fail(f"起点无法解析：{why_start}", next_="检查日期格式")
    end, why_end = _parse_any(second_text, _tz(str(params.get("zone") or ""))[0])
    if end is None:
        return R.fail(f"终点无法解析：{why_end}", next_="检查日期格式")
    seconds = (end - start).total_seconds()
    unit = str(params.get("unit") or "day").strip().lower()
    if unit in ("bizday", "workday", "工作日"):
        if start.date() > end.date():
            start, end = end, start
        days = 0
        cursor = start.date()
        while cursor < end.date():
            if cursor.weekday() < 5:
                days += 1
            cursor += dt.timedelta(days=1)
        key = [f"工作日：{days} 天（不含周末，未扣法定节假日）",
               f"自然日差：{(end.date() - start.date()).days} 天"]
        return R.ok(f"相差 {days} 个工作日", key=key, data={"bizdays": days, "seconds": seconds})
    factor = UNITS.get(unit, ("天", 86400))[1]
    value = seconds / factor
    label = UNITS.get(unit, ("天", 86400))[0]
    table = [
        ("毫秒", R.num(seconds * 1000, 0)),
        ("秒", R.num(seconds, 3)),
        ("分钟", R.num(seconds / 60, 3)),
        ("小时", R.num(seconds / 3600, 3)),
        ("天", R.num(seconds / 86400, 4)),
        ("周", R.num(seconds / 604800, 4)),
    ]
    key = [f"{label}（{unit}）：{R.num(value, 4)}"]
    key.extend(f"{name}：{amount}" for name, amount in table)
    key.append(f"绝对区间：{start.date()} → {end.date()}（{_weekday_cn(start)} → {_weekday_cn(end)}）")
    return R.ok(f"相差 {R.num(value, 4)} {label}", key=key,
                data={"seconds": seconds, "value": value, "unit": unit,
                      "start": start.isoformat(), "end": end.isoformat()})


def _add_months(value: dt.datetime, months: int) -> dt.datetime:
    """加月（月末夹取：1/31 + 1 月 = 2/28）。"""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _add(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    text = R.env_text(params, "text", "date", default=task)
    base, why = _parse_any(text, _tz(str(params.get("zone") or ""))[0])
    if base is None:
        return R.fail(why, next_='如 {"sub":"add","text":"2024-01-31","n":1,"unit":"month"}')
    amount = int(R.env_int(params, "n", 1, minimum=-100000, maximum=100000))
    unit = str(params.get("unit") or "day").strip().lower()
    if unit in ("day", "d", "天"):
        result = base + dt.timedelta(days=amount)
    elif unit in ("week", "w", "周"):
        result = base + dt.timedelta(weeks=amount)
    elif unit in ("month", "m", "月"):
        result = _add_months(base, amount)
    elif unit in ("year", "y", "年"):
        result = _add_months(base, amount * 12)
    elif unit in ("hour", "h", "小时"):
        result = base + dt.timedelta(hours=amount)
    elif unit in ("minute", "min", "分钟"):
        result = base + dt.timedelta(minutes=amount)
    elif unit in ("bizday", "workday", "工作日"):
        result = base
        step = 1 if amount >= 0 else -1
        remaining = abs(amount)
        while remaining:
            result += dt.timedelta(days=step)
            if result.weekday() < 5:
                remaining -= 1
    else:
        return R.fail(f"不支持的单位 {unit!r}", next_="unit 用 day/week/month/year/hour/minute/bizday")
    key = [
        f"原时间：{_stamp(base)}（{_weekday_cn(base)}）",
        f"结果：{_stamp(result)}（{_weekday_cn(result)}）",
        f"ISO：{result.isoformat()}",
    ]
    if result.day != base.day:
        key.append(f"注：月末夹取（{base.month} 月 {base.day} 日 → {result.month} 月 {result.day} 日）")
    return R.ok(f"{amount:+d} {unit} → {_stamp(result)}（{_weekday_cn(result)}）", key=key,
                data={"result": result.isoformat(), "epoch": int(result.timestamp()),
                      "weekday": _weekday_cn(result), "clamped": result.day != base.day})


def _cron(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    expr = str(params.get("expr") or params.get("text") or task or "").strip()
    if not expr:
        return R.fail("cron 需要 expr（5 段表达式）", next_='如 {"sub":"cron","expr":"*/5 9-18 * * 1-5"}')
    count = R.env_int(params, "n", 5, minimum=1, maximum=20)
    base, why = _now(params)
    if why:
        return R.fail(why, next_="now 用可解析的时间或去掉")
    hits, error = cron_next(expr, base, count)
    if error:
        return R.fail(error, next_='例：*/5 * * * *（每 5 分钟）、0 9 * * 1-5（工作日 9 点）',
                      key=[f"表达式：{expr}"])
    key = [f"{index}. {_stamp(hit)}（{_weekday_cn(hit)}）" for index, hit in enumerate(hits, 1)]
    return R.ok(f"{expr} 未来 {len(hits)} 次触发（从 {_stamp(base)} 起）", key=key,
                data={"expr": expr, "next": [hit.isoformat() for hit in hits]})


def _range(task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    start_text = R.env_text(params, "text", "from", "start", default=task)
    end_text = R.env_text(params, "other", "to", "end", default="")
    if not end_text:
        return R.fail("range 需要 text（起点）与 other（终点）",
                      next_='如 {"sub":"range","text":"2024-01-01","other":"2024-03-01","unit":"month"}')
    start, why_start = _parse_any(start_text)
    if start is None:
        return R.fail(why_start, next_="检查起点日期")
    end, why_end = _parse_any(end_text)
    if end is None:
        return R.fail(why_end, next_="检查终点日期")
    unit = str(params.get("unit") or "day").strip().lower()
    segments: list[tuple[str, str]] = []
    cursor = start
    guard = 0
    while cursor < end and guard < MAX_SEGMENTS * 4:
        guard += 1
        if unit in ("month", "m", "月"):
            next_cursor = _add_months(cursor.replace(day=1), 1)
        elif unit in ("week", "w", "周"):
            next_cursor = cursor + dt.timedelta(days=7)
        else:
            next_cursor = cursor + dt.timedelta(days=1)
        stop = min(next_cursor, end)
        segments.append((cursor.strftime("%Y-%m-%d"), stop.strftime("%Y-%m-%d")))
        cursor = next_cursor
        if len(segments) >= MAX_SEGMENTS:
            break
    truncated = cursor < end
    total = int((end - start).total_seconds() // 86400) + 1
    table = R.table(("序号", "起", "止"), [(index, a, b) for index, (a, b) in enumerate(segments, 1)],
                    max_rows=min(20, len(segments)), max_col=14)
    key = list(table)
    if truncated:
        key.append(f"…已截断到 {MAX_SEGMENTS} 段（总跨度 {total} 天）")
    return R.ok(f"拆成 {len(segments)} 段（按 {unit}）", key=key,
                data={"segments": segments, "count": len(segments), "truncated": truncated})


_SUB = {
    "now": _now_cmd,
    "parse": _parse_cmd,
    "format": _format_cmd,
    "diff": _diff,
    "add": _add,
    "cron": _cron,
    "range": _range,
}


def run(sub: str, task: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    """time 家族统一入口。"""
    handler = _SUB.get(sub)
    if handler is None:
        return R.fail(f"time 不支持 {sub}", next_="可用 sub：" + " ".join(_SUB))
    return handler(task, params or {}, budget)
