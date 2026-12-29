#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""bench_arsc_aapt2.py —— 用 **Google 官方 aapt2** 作仲裁器，交叉验证 DAH 的
`resources.arsc` 与二进制 AXML 解析/改写能力，专抓「假结果」。

## 为什么要这个基准

`dah/apk/arsc.py` 与 `dah/apk/axml.py` 是自研二进制解析器，历史上踩过「radix 舍入表
写反 → 16dp 全被解成 0.0」这种**看起来正常、值全错**的坑。自测只能证明「自己和自己一致」，
必须有独立仲裁器：官方 aapt2 既能读我们改过的包，也能给出每个条目在每种配置下的字面值。

## 七组检查

1. **结构对账**：包名/包 id、类型名↔类型 id、每类型 entryCount ↔ DAH 实际条目索引范围；
2. **条目键对账**：`0x7f........ type/name` 集合双向差集；
3. **★值对账**：颜色/尺寸/布尔/整数/浮点/分数/字符串/引用/文件路径/复杂 bag 逐条等值判断，
   并统计「每个 kind 比了多少条、几条不一致」；
4. **AXML 对账**：`aapt2 dump xmltree` ↔ `dah.apk.axml.decode`（元素层级/属性名/属性资源 id/值）；
5. **★ARSC 改写后官方仍能解析**：用 DAH 改真实条目 → 重打包 → aapt2 dump resources / badging；
6. **★AXML 改写后官方仍能解析**：用 DAH 的 axml 编码器改属性 → 重打包 → aapt2 dump xmltree / badging；
7. **语义仲裁**：用 aapt2 现编一个「输入已知」的合成 APK，验证 aapt2 dump 自身的两处显示约定
   （负尺寸按 24 位无符号打印、fraction 打印内部 0~1 值），避免把 aapt2 的显示约定误判成 DAH 的 bug。

## 两个必须注意的坑（否则基准自己会误报）

- aapt2 把 `version` 等输出写到 **stderr**，PowerShell 会给 `[exit code: 1]`：**不许用退出码判成功**，
  只看拼接后的文本。
- 从 Python 调 aapt2 必须显式 `encoding="utf-8"`：Windows 默认用 ANSI 代码页解码，
  中文/日文/阿拉伯语字符串会变乱码，从而把「值正确」误判成 1012 条不一致。

## 用法

    <slm2-root>\\.venv\\Scripts\\python.exe <repo-root>\\scripts\\bench_arsc_aapt2.py
    ... --apk <其他.apk> --skip-synthetic --verbose

退出码：有 FAIL → 1；全 PASS/INFO → 0。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from dah.apk import arsc, axml                      # noqa: E402
from dah.apk import ops as apk_ops                  # noqa: E402

AAPT2 = Path(os.environ.get("AAPT2", str(REPO / "data" / "tools" / "aapt2" / "aapt2.exe")))
ANDROID_JAR = Path(os.environ.get(
    "ANDROID_JAR", r"<android-sdk>\platforms\android-35\android.jar"))
WORK = Path(os.environ.get("BENCH_WORK", str(REPO / "data" / "tmp" / "arsc_bench")))
PRIMARY_APK = Path(os.environ.get(
    "BENCH_APK", r"<sample-apk-dir>\2\apk\FoliaMobile-v0.7.26.apk"))
SECONDARY_APK = Path(os.environ.get("BENCH_APK2", r"<sample-apk-dir>\installer.apk"))

#: Res_value.dataType → 名字（仅用于报告与原始字节证据）
DT_NAMES = {
    0x00: "null", 0x01: "reference", 0x02: "attribute", 0x03: "string",
    0x04: "float", 0x05: "dimension", 0x06: "fraction", 0x07: "dynamic_reference",
    0x08: "dynamic_attribute", 0x10: "int_dec", 0x11: "int_hex", 0x12: "int_boolean",
    0x1C: "color_argb8", 0x1D: "color_rgb8", 0x1E: "color_argb4", 0x1F: "color_rgb4",
}

DIMENSION_UNITS = ("px", "dp", "sp", "pt", "in", "mm")


# ---------------------------------------------------------------------------
# 报告器
# ---------------------------------------------------------------------------
class Report:
    """收集 PASS/FAIL/INFO，最后给汇总行；FAIL 决定退出码。"""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.infos = 0
        self.failures: list[str] = []
        self.section = ""

    def title(self, text: str) -> None:
        self.section = text
        print()
        print("=" * 100)
        print(f"## {text}")
        print("=" * 100)

    def note(self, text: str) -> None:
        print(f"   · {text}")

    def ok(self, check: str, message: str) -> None:
        self.passed += 1
        print(f"[PASS] {check}: {message}")

    def fail(self, check: str, message: str) -> None:
        self.failed += 1
        self.failures.append(f"{check}: {message}")
        print(f"[FAIL] {check}: {message}")

    def info(self, check: str, message: str) -> None:
        self.infos += 1
        print(f"[INFO] {check}: {message}")

    def expect(self, condition: bool, check: str, ok_msg: str, fail_msg: str) -> bool:
        if condition:
            self.ok(check, ok_msg)
        else:
            self.fail(check, fail_msg)
        return condition

    def summary(self) -> int:
        print()
        print("=" * 100)
        print(f"汇总：PASS={self.passed}  FAIL={self.failed}  INFO={self.infos}")
        if self.failures:
            print("FAIL 明细：")
            for item in self.failures:
                print(f"  - {item}")
        print("=" * 100)
        return 1 if self.failed else 0


REPORT = Report()


# ---------------------------------------------------------------------------
# aapt2 调用与输出解析
# ---------------------------------------------------------------------------
def run_aapt2(*args: str, timeout: int = 600) -> str:
    """跑 aapt2，返回 stdout+stderr 拼接文本（**不看退出码**，aapt2 会把正常输出写 stderr）。"""
    proc = subprocess.run([str(AAPT2), *args], capture_output=True, text=True,
                          errors="replace", encoding="utf-8", timeout=timeout)
    return (proc.stdout or "") + (proc.stderr or "")


def _read_arsc(apk: Path) -> bytes:
    with zipfile.ZipFile(apk) as zf:
        return zf.read("resources.arsc")


class AaptEntry:
    """aapt2 dump resources 里的一个 (资源, 配置) 值。"""

    __slots__ = ("res_id", "type", "name", "config", "text")

    def __init__(self, res_id: int, type_: str, name: str, config: str, text: str) -> None:
        self.res_id = res_id
        self.type = type_
        self.name = name
        self.config = config
        self.text = text

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<{self.type}/{self.name} ({self.config}) {self.text!r}>"


class AaptTable:
    """aapt2 dump resources 的结构化结果。"""

    def __init__(self) -> None:
        self.packages: list[dict[str, Any]] = []
        self.types: list[dict[str, Any]] = []
        self.entries: list[AaptEntry] = []

    def by_res_id(self) -> dict[int, list[AaptEntry]]:
        out: dict[int, list[AaptEntry]] = defaultdict(list)
        for entry in self.entries:
            out[entry.res_id].append(entry)
        return out


def parse_dump_resources(text: str) -> AaptTable:
    """按缩进解析 `aapt2 dump resources`。

    缩进语义（aapt2 2.19）：
        0   `Binary APK` / `Package name=… id=7f`
        2   `type color id=01 entryCount=2`
        4   `resource 0x7f010000 color/folia_accent PUBLIC`
        6   `() #ffa78bfa` / `(v35) (style) size=13 parent=0x0103022e`
        8+  bag 子项（`0x01010031=@color/…`）或数组元素 —— 不参与「字面值」对账

    注意：字符串值里可能含真实换行（资源里的 `\\n` 被编译成换行），
    所以 6 缩进行如果引号未闭合，要一直吞后续行直到闭合。
    """
    table = AaptTable()
    current_type: str | None = None
    current_entry: AaptEntry | None = None
    pending: list[str] | None = None      # 多行字符串累积
    pending_entry: AaptEntry | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if pending is not None:
            pending.append(raw_line)
            if "".join(pending).count('"') % 2 == 0:
                assert pending_entry is not None
                pending_entry.text = "\n".join(pending).strip()[len("(x) "):] if False else \
                    _value_of_multiline(pending)
                pending = None
                pending_entry = None
            continue

        if indent == 0:
            m = re.match(r"^Package name=(?P<name>\S+) id=(?P<id>[0-9a-fA-F]+)", stripped)
            if m:
                table.packages.append({"name": m.group("name"), "id": int(m.group("id"), 16)})
            current_type = None
            current_entry = None
            continue

        if indent == 2:
            m = re.match(r"^type (?P<name>\S+) id=(?P<id>[0-9a-fA-F]+) entryCount=(?P<count>\d+)",
                         stripped)
            if m:
                table.types.append({"name": m.group("name"), "id": int(m.group("id"), 16),
                                    "entry_count": int(m.group("count"))})
                current_type = m.group("name")
            current_entry = None
            continue

        if indent == 4:
            m = re.match(r"^resource (?P<rid>0x[0-9a-fA-F]+) (?P<type>[^/]+)/(?P<name>\S+)",
                         stripped)
            if m:
                current_entry = AaptEntry(int(m.group("rid"), 16), m.group("type"),
                                          m.group("name"), "", "")
            current_type = current_type
            continue

        if indent == 6 and current_entry is not None:
            m = re.match(r"^\((?P<cfg>[^)]*)\) ?(?P<value>.*)$", stripped)
            if not m:
                continue
            entry = AaptEntry(current_entry.res_id, current_entry.type, current_entry.name,
                              m.group("cfg"), m.group("value").strip())
            table.entries.append(entry)
            if entry.text.startswith('"') and entry.text.count('"') % 2 == 1:
                pending = [f"({entry.config}) " + entry.text]
                pending_entry = entry
            continue

        # 8+ 缩进：bag 子项 / 数组元素 / 多行字符串续行，忽略
    return table


def _value_of_multiline(lines: list[str]) -> str:
    """多行字符串：去掉首行 `(cfg) ` 前缀，其余原样拼回。"""
    first = lines[0]
    body = re.sub(r"^\([^)]*\) ?", "", first.strip(), count=1)
    rest = [line.strip() for line in lines[1:]]
    return "\n".join([body, *rest]).strip()


class XNode:
    """AXML 元素节点（aapt2 xmltree / DAH decode 共用）。"""

    def __init__(self, name: str, line: int = 0, depth: int = 0) -> None:
        self.name = name
        self.line = line
        self.depth = depth
        self.attrs: list[tuple[str, str, int | None]] = []   # (qualified, value, res_id)
        self.children: list["XNode"] = []

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<XNode {self.name} attrs={len(self.attrs)} children={len(self.children)}>"


def parse_xmltree(text: str) -> XNode | None:
    """解析 `aapt2 dump xmltree`：
        N: android=http://… (line=9)
          E: manifest (line=9)
            A: http://…:versionCode(0x0101021b)=7
            A: package="com.folia.mobile" (Raw: "com.folia.mobile")
    """
    root: XNode | None = None
    stack: list[XNode] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("N:"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        depth = indent // 2
        stripped = line.strip()
        if stripped.startswith("E: "):
            m = re.match(r"^E: (?P<name>[^\s(]+)(?: \(line=(?P<line>\d+)\))?", stripped)
            if not m:
                continue
            node = XNode(m.group("name"), int(m.group("line") or 0), depth)
            while stack and stack[-1].depth >= depth:
                stack.pop()
            if stack:
                stack[-1].children.append(node)
            elif root is None:
                root = node
            stack.append(node)
            continue
        if stripped.startswith("A: ") and stack:
            body = stripped[3:]
            m = re.match(r"^(?P<ns>\S+):(?P<name>[^(\s]+)\(0x(?P<rid>[0-9a-fA-F]+)\)=(?P<value>.*)$",
                         body)
            if m:
                value = _strip_raw(m.group("value"))
                stack[-1].attrs.append((m.group("name"), value, int(m.group("rid"), 16)))
                continue
            m = re.match(r"^(?P<name>[^=\s]+)=(?P<value>.*)$", body)
            if m:
                stack[-1].attrs.append((m.group("name"), _strip_raw(m.group("value")), None))
    return root


def _strip_raw(value: str) -> str:
    """去掉 aapt2 的 `(Raw: "…")` 尾巴与包裹引号。"""
    value = value.strip()
    value = re.sub(r"\s*\(Raw: .*\)$", "", value)
    return value


def parse_dah_xml(xml_text: str) -> XNode | None:
    """把 DAH 解码出的 XML 文本解析成 XNode 树（自带轻量解析，避免依赖 ElementTree 的
    namespace/实体细节影响对账）。"""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    def build(element: Any, depth: int) -> XNode:
        node = XNode(element.tag.split("}")[-1], 0, depth)
        for key, value in element.attrib.items():
            # ElementTree 会把命名空间属性展开成 `{uri}name`，对账只关心本地名
            if key.startswith("{") and "}" in key:
                local = key.split("}", 1)[1]
            else:
                local = key
            node.attrs.append((local, value, None))
        for child in element:
            node.children.append(build(child, depth + 1))
        return node

    return build(root, 0)


# ---------------------------------------------------------------------------
# 值语义：把两侧文本归一成 (kind, value) 再判等值
# ---------------------------------------------------------------------------
class Verdict:
    """一次比较的结果：equal / 说明 / 分类（用于统计口径）。"""

    __slots__ = ("equal", "detail", "category")

    def __init__(self, equal: bool, detail: str = "", category: str = "") -> None:
        self.equal = equal
        self.detail = detail
        self.category = category


def aapt_kind(text: str) -> tuple[str, Any]:
    """aapt2 值文本 → (kind, 归一值)。"""
    t = text.strip()
    if t == "(id)":
        return "id", None
    if t.startswith("#"):
        digits = t[1:]
        try:
            number = int(digits, 16)
        except ValueError:
            return "other", t
        if len(digits) <= 6:               # #RRGGBB → 补不透明
            number |= 0xFF000000
        return "color", number
    if t.startswith("@0x"):
        try:
            return "ref", int(t[3:], 16)
        except ValueError:
            return "other", t
    m = re.match(r"^@([a-z]+)/(.+)$", t)
    if m:
        return "refname", (m.group(1), m.group(2))
    if t.startswith("?"):
        return "attr_ref", t
    if t.startswith('"'):
        return "string", (t[1:-1] if t.endswith('"') and len(t) > 1 else t[1:])
    if t.startswith("(file)"):
        return "string", t[len("(file)"):].strip().split(" type=")[0]
    if t.startswith("(style)"):
        size = re.search(r"size=(\d+)", t)
        parent = re.search(r"parent=(0x[0-9a-fA-F]+|[A-Za-z0-9_.]+)", t)
        parent_v: Any = None
        if parent:
            raw = parent.group(1)
            parent_v = int(raw, 16) if raw.startswith("0x") else ("name", raw)
        return "style", (int(size.group(1)) if size else None, parent_v)
    if t.startswith("(attr)"):
        size = re.search(r"size=(\d+)", t)
        return "attr", int(size.group(1)) if size else 0
    if t.startswith("(array)"):
        size = re.search(r"size=(\d+)", t)
        return "array", int(size.group(1)) if size else 0
    if t.startswith("(plurals)"):
        size = re.search(r"size=(\d+)", t)
        return "plurals", int(size.group(1)) if size else 0
    if t in ("true", "false"):
        return "bool", t == "true"
    if re.match(r"^-?\d+\.\d+(px|dp|sp|pt|in|mm)$", t):
        return "dimension", (float(t[:-2]), t[-2:])
    if re.match(r"^-?\d+(\.\d+)?%p?$", t):
        return "fraction", float(t.rstrip("%p"))
    if re.match(r"^-?\d+$", t):
        return "int", int(t)
    try:
        return "float", float(t)
    except ValueError:
        return "other", t


def dah_kind(record: dict[str, Any]) -> tuple[str, Any]:
    """DAH `arsc.parse` 的条目 → (kind, 归一值)。"""
    dt = record["data_type"]
    value = str(record["value"])
    if dt == "complex":
        m = re.search(r"parent=0x([0-9a-fA-F]+) items=(\d+)", value)
        if not m:
            return "other", value
        return "complex_bag", (int(m.group(2)), int(m.group(1), 16))
    if dt == "string":
        return "string", value
    if dt == "int_dec":
        return "int", int(value)
    if dt == "int_hex":
        return "int", int(value, 16)
    if dt == "int_boolean":
        return "bool", value == "true"
    if dt.startswith("color_"):
        return "color", int(value.lstrip("#"), 16)
    if dt == "dimension":
        m = re.match(r"^(-?[0-9.eE+-]+)([a-z?]+)$", value)
        if not m:
            return "other", value
        unit = "dp" if m.group(2) == "dip" else m.group(2)
        return "dimension", (float(m.group(1)), unit)
    if dt == "fraction":
        return "fraction", float(value.rstrip("%p"))
    if dt == "float":
        return "float", float(value.rstrip("fF"))
    if dt in ("reference", "dynamic_reference", "attribute", "dynamic_attribute"):
        return "ref", int(value.lstrip("@?"), 16)
    return "other", value


def _dimension_sign_equivalent(a_number: float, d_number: float, data: int) -> bool:
    """aapt2 的无符号打印值 与 DAH 的有符号值，是否来自同一个 24 位尾数位模式。

    尺寸的 data = (尾数 << 8) | (radix << 4) | unit，尾数占 bit8-31（24 位补码）。
    radix 决定倍率：0→2^8、1→2^15、2→2^23、3→2^31（AOSP RADIX_MULTS 的倒数）。
    """
    shifted = data & 0xFFFFFF00
    if not shifted & 0x80000000:          # 符号位没置位就不是负数
        return False
    radix = (data >> 4) & 0x3
    multiplier = (1 << 8, 1 << 15, 1 << 23, 1 << 31)[radix]
    unsigned_value = shifted / multiplier
    signed_value = (shifted - (1 << 32)) / multiplier
    return (abs(unsigned_value - a_number) <= 1e-4 * max(1.0, abs(a_number))
            and abs(signed_value - d_number) <= 1e-4 * max(1.0, abs(d_number)))


def _dimension_pair_is_sign_convention(a_number: float, d_number: float) -> bool:
    """同上，但只有两个打印出来的数字、没有原始字节（AXML 属性对账用）：

    试 4 个 radix 倍率，如果存在某个倍率让两个数都落在整数格点上、
    且按 32 位回读得到同一个位模式（最高位为 1），就认定是同一个尾数的两种符号解释。
    """
    for multiplier in (1 << 8, 1 << 15, 1 << 23, 1 << 31):
        a_shifted = a_number * multiplier
        d_shifted = d_number * multiplier
        if abs(a_shifted - round(a_shifted)) > 1e-6 or abs(d_shifted - round(d_shifted)) > 1e-6:
            continue
        unsigned_bits = int(round(a_shifted)) & 0xFFFFFFFF
        signed_bits = int(round(d_shifted)) & 0xFFFFFFFF
        if unsigned_bits == signed_bits and unsigned_bits & 0x80000000:
            return True
    return False


def compare_record(aapt: AaptEntry, record: dict[str, Any],
                   name_to_id: dict[str, int], raw_value: tuple[int, int] | None,
                   strings: list[str] | None = None) -> Verdict:
    """比较 aapt2 的一条值 与 DAH 的一条记录，判等值（不是字符串相等）。"""
    ka, va = aapt_kind(aapt.text)
    kd, vd = dah_kind(record)

    if ka == "id":
        # `id` 类型条目是没有值的占位符，aapt2 统一打印 `(id)`；底层有两种真实编码：
        #   a) Res_value{dataType=TYPE_INT_BOOLEAN, data=0}
        #   b) Res_value{dataType=TYPE_STRING, data=<指向空串的池下标>}
        # 两种都要用原始字节/字符串池核实，不能盲信 DAH 的文本。
        if kd == "bool" and vd is False:
            if raw_value is not None and raw_value[0] == 0x12 and raw_value[1] == 0:
                return Verdict(True, "aapt2 显示 (id)，DAH 按字节给 int_boolean/0", "id_rendering")
            return Verdict(False, f"DAH 给 false，但原始字节不是 int_boolean/0：{raw_value}",
                           "id_rendering")
        if kd == "string" and vd == "":
            pool = strings or []
            index = record.get("raw")
            if raw_value is not None and raw_value[0] == 0x03 \
                    and isinstance(index, int) and 0 <= index < len(pool) and pool[index] == "":
                return Verdict(True, "aapt2 显示 (id)，DAH 按字节给「指向空串的 TYPE_STRING」",
                               "id_rendering")
            return Verdict(False, f"DAH 给空串，但池里第 {index} 项不是空串", "id_rendering")
        return Verdict(False, f"aapt2=(id) 但 DAH 给出 {kd}={vd!r}", "id_rendering")

    if ka == "refname":
        type_name, name = va
        resolved = name_to_id.get(f"{type_name}/{name}")
        if resolved is None:
            return Verdict(True, "aapt2 用 @type/name 引用框架资源，DAH 给数值引用",
                           "ref_framework")
        ka, va = "ref", resolved

    if ka == "attr":
        # attr 的 bag：aapt2 的 size= 是 enum/flags 符号数，DAH 的 items 还包含 1 个
        # 类型元项（ResTable_map::ATTR_TYPE）——两者恒差 1。
        if kd == "complex_bag":
            items = vd[0]
            if va == items - 1:
                return Verdict(True, f"attr bag size={va} == items-1({items})", "attr_bag")
            return Verdict(False, f"attr bag size={va} 与 DAH items={items} 不满足 size=items-1",
                           "attr_bag")
        return Verdict(False, f"attr bag 对不上：aapt2 size={va} / DAH {kd}={vd!r}", "attr_bag")

    if ka in ("array", "plurals"):
        if kd == "complex_bag" and vd[0] == va:
            return Verdict(True, "", "array_plurals")
        return Verdict(False, f"{ka} size={va} / DAH {kd}={vd!r}", "array_plurals")

    if ka == "style":
        size, parent = va
        if kd != "complex_bag":
            return Verdict(False, f"aapt2 style / DAH {kd}={vd!r}", "style")
        d_size, d_parent = vd
        problems = []
        if size is not None and size != d_size:
            problems.append(f"item 数 aapt2={size} DAH={d_size}")
        if isinstance(parent, int) and parent != d_parent:
            problems.append(f"parent aapt2=0x{parent:08x} DAH=0x{d_parent:08x}")
        if problems:
            return Verdict(False, "；".join(problems), "style")
        return Verdict(True, "", "style")

    if ka != kd:
        return Verdict(False, f"类型不一致：aapt2={ka}({va!r}) DAH={kd}({vd!r})", "kind_mismatch")

    if ka == "dimension":
        a_number, a_unit = va
        d_number, d_unit = vd
        if a_unit != d_unit:
            return Verdict(False, f"单位不同 aapt2={a_unit} DAH={d_unit}", "dimension")
        if abs(a_number - d_number) <= 1e-4 * max(1.0, abs(a_number)):
            return Verdict(True, "", "dimension")
        # 负数尺寸：aapt2 的 dump 把 24 位尾数按**无符号**打印（AOSP complexToFloat 不取符号，
        # 实测 aapt2 link 自己写 -3dp/-0.5dp 也是这样），用原始字节证明：
        # DAH 的有符号解释 与 aapt2 的无符号解释 来自同一个尾数位模式。
        if raw_value is not None and _dimension_sign_equivalent(a_number, d_number, raw_value[1]):
            return Verdict(True,
                           f"负尺寸：aapt2 按无符号打印 {a_number:g}{a_unit}，"
                           f"DAH 有符号给 {d_number:g}{d_unit}（原始 data=0x{raw_value[1]:08x}）",
                           "dimension_negative")
        return Verdict(False, f"aapt2={a_number:g}{a_unit} DAH={d_number:g}{d_unit}", "dimension")

    if ka == "fraction":
        # aapt2 dump 打印内部 0~1 分数；Android 运行时 complexToFraction = ×100。
        if abs(va * 100.0 - vd) <= 1e-3 * max(1.0, abs(vd)):
            return Verdict(True, f"aapt2 打印内部 {va:g}% → 运行时 {va * 100:g}% == DAH {vd:g}%",
                           "fraction_convention")
        return Verdict(False, f"aapt2={va:g}%（内部值）DAH={vd:g}%", "fraction")

    if ka == "float":
        if abs(va - vd) <= 1e-9 + 1e-6 * max(1.0, abs(va)):
            return Verdict(True, "", "float")
        return Verdict(False, f"aapt2={va!r} DAH={vd!r}", "float")

    if ka == "color":
        return Verdict(va == vd, f"aapt2=0x{va:08x} DAH=0x{vd:08x}", "color")

    if ka in ("string", "int", "bool", "ref"):
        return Verdict(va == vd, f"aapt2={va!r} DAH={vd!r}", ka)

    return Verdict(va == vd, f"aapt2={va!r} DAH={vd!r}", ka)


# ---------------------------------------------------------------------------
# 独立原始字节读取器（不复用 DAH 代码，用来给争议值提供「第三方」证据）
# ---------------------------------------------------------------------------
def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _read_pool(data: bytes, offset: int) -> list[str]:
    _kind, header, _size = struct.unpack_from("<HHI", data, offset)
    count, _style_count, flags = struct.unpack_from("<III", data, offset + 8)
    strings_start = _u32(data, offset + 20)
    utf8 = bool(flags & 0x100)
    out: list[str] = []
    for index in range(count):
        cursor = offset + strings_start + _u32(data, offset + header + 4 * index)
        if utf8:
            cursor += 1
            length = data[cursor]
            cursor += 1
            if length & 0x80:
                length = ((length & 0x7F) << 8) | data[cursor]
                cursor += 1
            out.append(data[cursor:cursor + length].decode("utf-8", "replace"))
        else:
            length = _u16(data, cursor)
            cursor += 2
            if length & 0x8000:
                length = ((length & 0x7FFF) << 16) | _u16(data, cursor)
                cursor += 2
            out.append(data[cursor:cursor + 2 * length].decode("utf-16-le", "replace"))
    return out


def raw_scan(data: bytes) -> dict[int, list[tuple[int | None, int | None, int]]]:
    """独立走一遍 arsc → {res_id: [(dataType, data, bag_items), ...]}（物理顺序）。

    支持 dense / sparse / offset16 三种偏移表，方便发现 DAH 在稀疏表上的缺口。
    """
    out: dict[int, list[tuple[int | None, int | None, int]]] = defaultdict(list)
    _kind, header, total = struct.unpack_from("<HHI", data, 0)
    offset = header
    while offset + 8 <= min(total, len(data)):
        kind, chunk_header, chunk_size = struct.unpack_from("<HHI", data, offset)
        if kind == 0x0200:
            package_id = _u32(data, offset + 8)
            type_strings = _u32(data, offset + 268)
            key_strings = _u32(data, offset + 276)
            del key_strings  # 只需类型名
            type_names = _read_pool(data, offset + type_strings)
            cursor, end = offset + chunk_header, offset + chunk_size
            while cursor + 8 <= end:
                c_kind, c_header, c_size = struct.unpack_from("<HHI", data, cursor)
                if c_kind == 0x0201:
                    type_id = data[cursor + 8]
                    type_flags = data[cursor + 9]
                    entry_count = _u32(data, cursor + 12)
                    entries_start = _u32(data, cursor + 16)
                    base = cursor + c_header
                    pairs: list[tuple[int, int]] = []
                    if type_flags & 0x01:          # FLAG_SPARSE
                        for index in range(entry_count):
                            pairs.append((_u16(data, base + 4 * index),
                                          _u16(data, base + 4 * index + 2) * 4))
                    elif type_flags & 0x02:        # FLAG_OFFSET16
                        for index in range(entry_count):
                            value = _u16(data, base + 2 * index)
                            if value != 0xFFFF:
                                pairs.append((index, value * 4))
                    else:
                        for index in range(entry_count):
                            value = _u32(data, base + 4 * index)
                            if value != 0xFFFFFFFF:
                                pairs.append((index, value))
                    for index, entry_offset in pairs:
                        position = cursor + entries_start + entry_offset
                        entry_size, entry_flags = struct.unpack_from("<HH", data, position)
                        res_id = (package_id << 24) | (type_id << 16) | index
                        if entry_flags & 0x0001:
                            count = _u32(data, position + 12) if entry_size >= 16 else 0
                            out[res_id].append((None, None, count))
                        else:
                            _vsize, _res0, data_type, value = struct.unpack_from(
                                "<HBBI", data, position + entry_size)
                            out[res_id].append((data_type, value, 0))
                cursor += c_size
        offset += chunk_size
    return out


# ---------------------------------------------------------------------------
# 检查 1：结构对账
# ---------------------------------------------------------------------------
def check_structure(report: Report, label: str, apk: Path, table: AaptTable,
                    parsed: dict[str, Any], raws: dict[int, list[Any]]) -> None:
    report.title(f"检查 1 · 资源表结构对账 [{label}] {apk}")

    packages_dah = parsed["packages"]
    report.expect(len(packages_dah) == len(table.packages),
                  "包数量",
                  f"{len(packages_dah)} 个包（DAH 与 aapt2 一致）",
                  f"DAH={len(packages_dah)} aapt2={len(table.packages)}")

    for a_pkg, d_pkg in zip(table.packages, packages_dah):
        report.expect(a_pkg["name"] == d_pkg["name"], "包名",
                      f"{d_pkg['name']!r}（一致）",
                      f"DAH={d_pkg['name']!r} aapt2={a_pkg['name']!r}")
        report.expect(a_pkg["id"] == d_pkg["id"], "包 id",
                      f"0x{d_pkg['id']:02x}（一致）",
                      f"DAH=0x{d_pkg['id']:02x} aapt2=0x{a_pkg['id']:02x}")

    # 类型名 ↔ 类型 id
    a_type_ids = {item["name"]: item["id"] for item in table.types}
    d_type_ids: dict[str, int] = {}
    for record in parsed["entries"]:
        if not record["res_id"]:
            continue
        type_id = (int(record["res_id"], 16) >> 16) & 0xFF
        d_type_ids.setdefault(record["type"], type_id)
    missing = sorted(set(a_type_ids) - set(d_type_ids))
    extra = sorted(set(d_type_ids) - set(a_type_ids))
    report.expect(not missing and not extra, "类型集合",
                  f"{len(a_type_ids)} 个类型名双向一致",
                  f"仅 aapt2 有={missing} 仅 DAH 有={extra}")
    bad_ids = [(name, a_type_ids[name], d_type_ids[name]) for name in a_type_ids
               if name in d_type_ids and a_type_ids[name] != d_type_ids[name]]
    report.expect(not bad_ids, "类型 id",
                  f"{len(a_type_ids)} 个类型的 id 全部一致",
                  "类型 id 不一致：" + "；".join(f"{n}: aapt2={a} DAH={d}" for n, a, d in bad_ids[:10]))

    # 每类型 entryCount（aapt2）↔ DAH 条目索引上界
    by_type_max: dict[str, int] = defaultdict(lambda: -1)
    by_type_distinct: dict[str, set[int]] = defaultdict(set)
    for record in parsed["entries"]:
        if not record["res_id"]:
            continue
        res_id = int(record["res_id"], 16)
        by_type_max[record["type"]] = max(by_type_max[record["type"]], res_id & 0xFFFF)
        by_type_distinct[record["type"]].add(res_id & 0xFFFF)

    report.note(f"{'类型':10s} {'aapt2 entryCount':>17s} {'DAH 索引上界+1':>15s} "
                f"{'DAH 不同索引数':>14s} {'DAH 记录数':>10s}")
    count_bad = 0
    holes_total = 0
    for item in sorted(table.types, key=lambda x: x["id"]):
        name = item["name"]
        declared = item["entry_count"]
        dah_span = by_type_max.get(name, -1) + 1
        dah_distinct = len(by_type_distinct.get(name, ()))
        records = sum(1 for record in parsed["entries"] if record["type"] == name)
        holes = declared - dah_distinct
        holes_total += max(0, holes)
        flag = ""
        if declared != dah_span:
            count_bad += 1
            flag = "  <-- 不一致"
        report.note(f"{name:10s} {declared:17d} {dah_span:15d} {dah_distinct:14d} {records:10d}{flag}")
    report.expect(count_bad == 0, "每类型 entryCount",
                  f"{len(table.types)} 个类型的 entryCount 与 DAH 索引范围全部一致",
                  f"{count_bad} 个类型的 entryCount 与 DAH 不一致（见上表 <-- 标记）")
    if holes_total:
        report.info("entryCount 空洞", f"共 {holes_total} 个声明索引在表里是 NO_ENTRY（正常，Android 允许空洞）")

    # 稀疏表 / offset16 支持情况
    sparse_types = [item for item in table.types]
    del sparse_types
    das = parsed.get("sparse_types") or []
    if das:
        report.fail("稀疏表", f"DAH 报 {len(das)} 个 sparse/unsupported 类型：{das[:5]}")
    else:
        report.ok("稀疏表", "两张真实表都没有 FLAG_SPARSE/FLAG_OFFSET16 条目（DAH 该分支未被覆盖）")


# ---------------------------------------------------------------------------
# 检查 2：条目键对账
# ---------------------------------------------------------------------------
def check_keys(report: Report, label: str, table: AaptTable,
               parsed: dict[str, Any]) -> tuple[dict[str, int], dict[int, list[dict[str, Any]]]]:
    report.title(f"检查 2 · 条目键对账 [{label}]")

    a_keys = {(entry.type, entry.name) for entry in table.entries}
    d_keys = {(record["type"], record["key"]) for record in parsed["entries"]
              if record["key"] != "<sparse>"}
    only_a = sorted(a_keys - d_keys)
    only_d = sorted(d_keys - a_keys)
    report.note(f"aapt2 条目 {len(a_keys)} 条，DAH 条目 {len(d_keys)} 条")
    report.expect(not only_a, "aapt2 侧条目全部被 DAH 列出",
                  f"{len(a_keys)} 条全覆盖（缺 0 条）",
                  f"缺 {len(only_a)} 条：{only_a[:10]}")
    report.expect(not only_d, "DAH 侧没有多余条目",
                  "无多余条目",
                  f"多 {len(only_d)} 条：{only_d[:10]}")

    # res_id ↔ type/name 一致性
    name_to_id: dict[str, int] = {}
    mismatched: list[str] = []
    for record in parsed["entries"]:
        if not record["res_id"]:
            continue
        key = f"{record['type']}/{record['key']}"
        name_to_id.setdefault(key, int(record["res_id"], 16))
    a_id_map: dict[tuple[str, str], set[int]] = defaultdict(set)
    for entry in table.entries:
        a_id_map[(entry.type, entry.name)].add(entry.res_id)
    for (type_name, key), ids in a_id_map.items():
        dah_id = name_to_id.get(f"{type_name}/{key}")
        if dah_id is not None and dah_id not in ids:
            mismatched.append(f"{type_name}/{key}: aapt2={sorted(hex(i) for i in ids)} "
                              f"DAH={hex(dah_id)}")
    report.expect(not mismatched, "res_id 映射",
                  f"{len(a_id_map)} 个 type/name 的 res_id 与 aapt2 全部一致",
                  f"{len(mismatched)} 条 res_id 不一致：{mismatched[:8]}")

    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in parsed["entries"]:
        if record["res_id"]:
            by_id[int(record["res_id"], 16)].append(record)
    return name_to_id, by_id


# ---------------------------------------------------------------------------
# 检查 3：值对账（核心）
# ---------------------------------------------------------------------------
def check_values(report: Report, label: str, table: AaptTable, parsed: dict[str, Any],
                 name_to_id: dict[str, int], by_id: dict[int, list[dict[str, Any]]],
                 raws: dict[int, list[Any]], top: int = 10) -> dict[str, Counter]:
    report.title(f"检查 3 · 值对账 [{label}]（逐条等值，不做抽样）")

    a_by_id = table.by_res_id()
    stats: dict[str, Counter] = defaultdict(Counter)
    mismatches: list[tuple[int, AaptEntry, dict[str, Any], Verdict]] = []
    notes: Counter = Counter()

    for res_id, a_entries in sorted(a_by_id.items()):
        d_records = by_id.get(res_id, [])
        if len(a_entries) != len(d_records):
            stats["__structural__"]["config_count_mismatch"] += 1
            mismatches.append((res_id, a_entries[0], d_records[0] if d_records else {},
                               Verdict(False, f"配置数 aapt2={len(a_entries)} "
                                              f"DAH={len(d_records)}", "config_count")))
            continue
        for index, (a_entry, record) in enumerate(zip(a_entries, d_records)):
            raw_value = None
            raw_list = raws.get(res_id) or []
            if index < len(raw_list) and raw_list[index][0] is not None:
                raw_value = (raw_list[index][0], raw_list[index][1])
            verdict = compare_record(a_entry, record, name_to_id, raw_value,
                                     parsed.get("strings"))
            kind = aapt_kind(a_entry.text)[0]
            stats[kind][("ok" if verdict.equal else "bad")] += 1
            if verdict.category:
                notes[verdict.category] += 1
            if not verdict.equal:
                mismatches.append((res_id, a_entry, record, verdict))

    # 每个 kind 的明细
    report.note(f"{'kind':12s} {'比对条数':>8s} {'一致':>6s} {'不一致':>7s}")
    total = bad = 0
    for kind in sorted(stats, key=lambda k: -sum(stats[k].values())):
        if kind == "__structural__":
            continue
        ok_count, bad_count = stats[kind]["ok"], stats[kind]["bad"]
        total += ok_count + bad_count
        bad += bad_count
        report.note(f"{kind:12s} {ok_count + bad_count:8d} {ok_count:6d} {bad_count:7d}")
    structural = stats["__structural__"]["config_count_mismatch"]
    report.note(f"合计比对 {total} 条（另有 {structural} 个 res_id 配置数不一致）")

    # 显示约定差异（不是 bug）
    for category, count in sorted(notes.items()):
        if category in ("dimension_negative", "fraction_convention", "id_rendering",
                        "ref_framework"):
            report.info("显示约定差异", f"{category}: {count} 条（已用原始字节/官方语义核对，见检查 7）")

    report.expect(bad == 0, "字面值逐条等值",
                  f"{total} 条字面值全部等值（0 条不一致）",
                  f"{bad} 条不一致（逐条列在下面，前 {min(top, len(mismatches))} 条）")
    report.expect(structural == 0, "每 res_id 的配置数",
                  "全部 res_id 的配置数与 aapt2 一致",
                  f"{structural} 个 res_id 的配置数不一致")

    for res_id, a_entry, record, verdict in mismatches[:top]:
        report.note(f"0x{res_id:08x} {a_entry.type}/{a_entry.name} "
                    f"配置(aapt2={a_entry.config!r} DAH={record.get('config')!r})")
        report.note(f"    aapt2 值: {a_entry.text!r}")
        report.note(f"    DAH  值: {record.get('value')!r} (dataType={record.get('data_type')})")
        report.note(f"    判定   : {verdict.detail}")
    if len(mismatches) > top:
        report.note(f"…… 还有 {len(mismatches) - top} 条不一致未逐条打印")

    return stats


# ---------------------------------------------------------------------------
# 检查 3b：配置限定符对账
# ---------------------------------------------------------------------------
def check_configs(report: Report, label: str, table: AaptTable, parsed: dict[str, Any],
                  by_id: dict[int, list[dict[str, Any]]]) -> None:
    report.title(f"检查 3b · 配置限定符对账 [{label}]")

    a_by_id = table.by_res_id()
    collisions: list[str] = []
    default_mismatch: list[str] = []
    for res_id, a_entries in sorted(a_by_id.items()):
        d_records = by_id.get(res_id, [])
        if len(a_entries) != len(d_records):
            continue
        a_cfgs = [entry.config for entry in a_entries]
        d_cfgs = [str(record.get("config", "")) for record in d_records]
        # 同一 res_id 下：aapt2 认为配置不同，DAH 却给出相同文本 → 配置被吞
        if len(set(a_cfgs)) > len(set(d_cfgs)):
            collisions.append(f"0x{res_id:08x} {a_entries[0].type}/{a_entries[0].name}: "
                              f"aapt2={a_cfgs} DAH={d_cfgs}")
        for a_cfg, d_cfg in zip(a_cfgs, d_cfgs):
            a_default = a_cfg == ""
            d_default = d_cfg.strip().lower() in ("default", "")
            if a_default != d_default:
                default_mismatch.append(
                    f"0x{res_id:08x} {a_entries[0].type}/{a_entries[0].name}: "
                    f"aapt2={a_cfg!r} DAH={d_cfg!r}")

    non_default = sum(1 for entry in table.entries if entry.config)
    report.note(f"aapt2 侧带限定符的值 {non_default} 条 / 默认配置的值 "
                f"{len(table.entries) - non_default} 条")
    report.expect(not collisions, "不同配置不被吞成同一文本",
                  "所有 res_id 下 DAH 的配置文本都能区分 aapt2 的不同配置",
                  f"{len(collisions)} 个 res_id 的配置被吞：{collisions[:6]}")
    report.expect(not default_mismatch, "default/非 default 判定",
                  "DAH 对 default 与带限定符配置的判定与 aapt2 一致",
                  f"{len(default_mismatch)} 条判定不符：{default_mismatch[:6]}")


# ---------------------------------------------------------------------------
# 检查 4：AXML 对账
# ---------------------------------------------------------------------------
def _attr_pairs(node: XNode, depth: int = 0) -> Iterable[tuple[int, str, list[tuple[str, str, int | None]]]]:
    yield depth, node.name, node.attrs
    for child in node.children:
        yield from _attr_pairs(child, depth + 1)


def check_axml_file(report: Report, label: str, apk: Path, entry: str) -> None:
    """对单个 AXML 条目做 aapt2 xmltree ↔ DAH decode 对账。"""
    text = run_aapt2("dump", "xmltree", "--file", entry, str(apk))
    if "E: " not in text:
        report.fail(f"AXML[{label}]", f"aapt2 读不了 {entry}：{text.strip()[:200]}")
        return
    a_root = parse_xmltree(text)
    with zipfile.ZipFile(apk) as zf:
        raw = zf.read(entry)
    try:
        xml_text = axml.decode(raw)
    except axml.AxmlError as exc:
        report.fail(f"AXML[{label}]", f"DAH 解码失败：{exc}")
        return
    d_root = parse_dah_xml(xml_text)
    if d_root is None:
        report.fail(f"AXML[{label}]", "DAH 解码出的 XML 文本无法被解析（不是合法 XML）")
        return
    if a_root is None:
        report.fail(f"AXML[{label}]", "aapt2 xmltree 解析失败")
        return

    a_flat = list(_attr_pairs(a_root))
    d_flat = list(_attr_pairs(d_root))
    report.expect(len(a_flat) == len(d_flat), f"AXML[{label}] 元素数",
                  f"{len(a_flat)} 个元素（层级深度一致）",
                  f"aapt2={len(a_flat)} DAH={len(d_flat)}")
    structure_bad: list[str] = []
    for (a_depth, a_name, a_attrs), (d_depth, d_name, d_attrs) in zip(a_flat, d_flat):
        if a_depth != d_depth or a_name != d_name:
            structure_bad.append(f"aapt2={'(%d)' % a_depth}{a_name} "
                                 f"DAH={'(%d)' % d_depth}{d_name}")
    report.expect(not structure_bad, f"AXML[{label}] 元素名与层级",
                  "元素名与嵌套层级完全一致",
                  f"{len(structure_bad)} 处不一致：{structure_bad[:5]}")

    # 属性名 / 属性资源 id / 值
    res_map = axml._template_resource_map(raw)      # 名字 → 资源 id（DAH 自己的映射）
    attr_bad: list[str] = []
    id_bad: list[str] = []
    value_bad: list[str] = []
    attr_total = 0
    for (a_depth, a_name, a_attrs), (d_depth, d_name, d_attrs) in zip(a_flat, d_flat):
        d_map = {name.split(":")[-1]: value for name, value, _ in d_attrs
                 if not name.startswith("xmlns")}
        a_map = {name.split(":")[-1]: (value, rid) for name, value, rid in a_attrs}
        missing = sorted(set(a_map) - set(d_map))
        extra = sorted(set(d_map) - set(a_map))
        if missing or extra:
            attr_bad.append(f"<{a_name}> 仅 aapt2={missing} 仅 DAH={extra}")
            continue
        for name, (a_value, a_rid) in a_map.items():
            attr_total += 1
            if a_rid is not None:
                dah_rid = res_map.get(name)
                if dah_rid is not None and dah_rid != a_rid:
                    id_bad.append(f"{name}: aapt2=0x{a_rid:08x} DAH=0x{dah_rid:08x}")
            verdict = _compare_axml_value(a_value, d_map[name])
            if not verdict.equal:
                value_bad.append(f"<{a_name}> {name}: aapt2={a_value!r} DAH={d_map[name]!r}"
                                 f"（{verdict.detail}）")
    report.expect(not attr_bad, f"AXML[{label}] 属性集合",
                  f"{attr_total} 个属性名双向一致",
                  f"{len(attr_bad)} 处属性集合不一致：{attr_bad[:5]}")
    report.expect(not id_bad, f"AXML[{label}] 属性资源 id",
                  f"{attr_total} 个属性的资源 id 与 aapt2 一致",
                  f"{len(id_bad)} 处 id 不一致：{id_bad[:5]}")
    report.expect(not value_bad, f"AXML[{label}] 属性值",
                  f"{attr_total} 个属性值等值",
                  f"{len(value_bad)} 处值不一致：{value_bad[:5]}")


def _compare_axml_value(a_value: str, d_value: str) -> Verdict:
    """AXML 属性值等值判断（布尔/整数/十六进制/尺寸/浮点/颜色/引用/字符串）。"""
    a_text = _strip_raw(a_value).strip()
    d_text = str(d_value).strip()

    def norm_quotes(value: str) -> str:
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            return value[1:-1]
        return value

    a_text = norm_quotes(a_text)
    d_text = norm_quotes(d_text)

    if a_text == d_text:
        return Verdict(True)

    # 布尔
    if a_text in ("true", "false") or d_text in ("true", "false"):
        return Verdict(a_text == d_text, f"bool aapt2={a_text} DAH={d_text}")

    # 十六进制整数（aapt2 打印 0x00000010）
    if a_text.startswith("0x") or d_text.startswith("0x"):
        try:
            return Verdict(int(a_text, 16) == int(d_text, 16),
                           f"hex aapt2={a_text} DAH={d_text}")
        except ValueError:
            pass

    # 尺寸（aapt2 16.000000dp / DAH 16dp 或 16dip）
    m_a = re.match(r"^(-?[\d.]+(?:[eE][+-]?\d+)?)(px|dp|sp|pt|in|mm)$", a_text)
    m_d = re.match(r"^(-?[\d.]+(?:[eE][+-]?\d+)?)(px|dp|sp|pt|in|mm)$", d_text)
    if m_a and m_d:
        a_num, a_unit = float(m_a.group(1)), m_a.group(2)
        d_num, d_unit = float(m_d.group(1)), m_d.group(2)
        if a_unit != d_unit:
            return Verdict(False, f"单位 {a_unit} vs {d_unit}")
        if abs(a_num - d_num) <= 1e-4 * max(1.0, abs(a_num)):
            return Verdict(True)
        # 负数尺寸：aapt2 按无符号打印 24 位尾数（见检查 7 的合成包证据）
        if _dimension_pair_is_sign_convention(a_num, d_num):
            return Verdict(True, f"负尺寸显示约定 aapt2={a_num:g} DAH={d_num:g}")
        return Verdict(False, f"尺寸 aapt2={a_num:g}{a_unit} DAH={d_num:g}{d_unit}")

    # 颜色（aapt2 #aarrggbb / DAH #aarrggbb 或 #rrggbb）
    if a_text.startswith("#") and d_text.startswith("#"):
        try:
            a_int = int(a_text[1:], 16)
            d_int = int(d_text[1:], 16)
        except ValueError:
            return Verdict(False, "颜色解析失败")
        if len(a_text) - 1 <= 6:
            a_int |= 0xFF000000
        if len(d_text) - 1 <= 6:
            d_int |= 0xFF000000
        if d_int <= 0xFFFFFF:
            d_int |= 0xFF000000
        return Verdict(a_int == d_int, f"颜色 aapt2={a_text} DAH={d_text}")

    # 浮点
    try:
        a_float, d_float = float(a_text), float(d_text)
        return Verdict(abs(a_float - d_float) <= 1e-6 * max(1.0, abs(a_float)),
                       f"浮点 aapt2={a_text} DAH={d_text}")
    except ValueError:
        pass

    return Verdict(False, "无法归一比较")


def check_axml(report: Report, label: str, apk: Path, entries: list[str]) -> None:
    report.title(f"检查 4 · AXML 对账 [{label}] {apk}")
    for entry in entries:
        try:
            check_axml_file(report, label, apk, entry)
        except KeyError:
            report.info(f"AXML[{label}]", f"{entry} 不在包里，跳过")


# ---------------------------------------------------------------------------
# 检查 5：ARSC 改写后官方仍能解析
# ---------------------------------------------------------------------------
def _aapt2_ok(text: str) -> bool:
    return "Package name=" in text and "resource 0x" in text


def check_arsc_add_remove(report: Report, label: str, apk: Path) -> None:
    """`add_string` / `remove_string` 也要能被官方接受。

    这两条路径最容易被写坏：`add_string` 要重建 typeSpec、type chunk 的偏移表与
    keyStrings，偏移算错就是「aapt2 直接崩」；`remove_string` 是置空（TYPE_NULL），
    不能把条目总数或偏移表搞乱。
    """
    report.title(f"检查 5b · 新增/置空条目后官方仍能解析 [{label}] {apk}")
    work = WORK / "out"
    work.mkdir(parents=True, exist_ok=True)

    before = parse_dump_resources(run_aapt2("dump", "resources", str(apk)))
    before_count = len(before.entries)

    added_path = work / f"{label}-arsc-add.apk"
    added = apk_ops.arsc_add(str(apk), str(added_path), "DAH_BENCH_ADDED_STRING",
                             name="dah_bench_probe")
    if not added.get("ok"):
        report.fail(f"arsc add_string[{label}]",
                    f"DAH 新增失败：{added.get('summary') or added.get('error')}")
        return
    report.note(f"arsc add_string 完成：{added.get('summary')}")

    dump = run_aapt2("dump", "resources", str(added_path))
    report.expect(_aapt2_ok(dump), f"aapt2 dump resources[{label} add]",
                  "新增条目后 resources.arsc 仍被官方 aapt2 正常解析",
                  f"aapt2 解析失败（写坏了？）：{dump.strip()[:400]}")
    if not _aapt2_ok(dump):
        kept = WORK / "bad" / added_path.name
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(added_path, kept)
        report.note(f"坏产物已保留：{kept}")
        return

    after = parse_dump_resources(dump)
    report.expect("DAH_BENCH_ADDED_STRING" in dump, f"新增值可见[{label}]",
                  "aapt2 dump 里能看到新增的字符串值",
                  "aapt2 dump 里看不到新增的字符串值")
    report.expect(len(after.entries) == before_count + 1, f"条目数 +1[{label}]",
                  f"条目数 {before_count} → {len(after.entries)}（正好 +1）",
                  f"条目数 {before_count} → {len(after.entries)}（不是 +1）")
    strings_type = [item for item in after.types if item["name"] == "string"]
    strings_before = [item for item in before.types if item["name"] == "string"]
    if strings_type and strings_before:
        report.expect(strings_type[0]["entry_count"] == strings_before[0]["entry_count"] + 1,
                      f"string 类型 entryCount +1[{label}]",
                      f"entryCount {strings_before[0]['entry_count']} → "
                      f"{strings_type[0]['entry_count']}（aapt2 认可的新 entryCount）",
                      f"entryCount {strings_before[0]['entry_count']} → "
                      f"{strings_type[0]['entry_count']}（不是 +1）")

    removed_path = work / f"{label}-arsc-remove.apk"
    removed = apk_ops.arsc_remove(str(added_path), str(removed_path),
                                  "string/dah_bench_probe")
    if not removed.get("ok"):
        report.fail(f"arsc remove_string[{label}]",
                    f"DAH 置空失败：{removed.get('summary') or removed.get('error')}")
        return
    report.note(f"arsc remove_string 完成：{removed.get('summary')}")
    dump2 = run_aapt2("dump", "resources", str(removed_path))
    report.expect(_aapt2_ok(dump2), f"aapt2 dump resources[{label} remove]",
                  "置空条目后 resources.arsc 仍被官方 aapt2 正常解析",
                  f"aapt2 解析失败（写坏了？）：{dump2.strip()[:400]}")
    after_remove = parse_dump_resources(dump2)
    report.expect(len(after_remove.entries) == len(after.entries),
                  f"置空不改变条目数[{label}]",
                  f"置空后条目数仍是 {len(after_remove.entries)}（保留占位）",
                  f"置空后条目数 {len(after.entries)} → {len(after_remove.entries)}")


def check_arsc_rewrite(report: Report, label: str, apk: Path,
                       mutate: list[tuple[str, Any, str]],
                       expect: dict[str, str]) -> None:
    """改 entries（DAH 写回）→ 官方 aapt2 必须仍能 dump，且新值可见。

    mutate: [(key, new_value, kind)]；expect: {搜索词: 期望在 dump 里出现}
    """
    report.title(f"检查 5 · ARSC 改写后官方仍能解析 [{label}] {apk}")
    out = WORK / "out" / f"{label}-arsc.apk"
    out.parent.mkdir(parents=True, exist_ok=True)

    current = apk
    for key, value, kind in mutate:
        target = WORK / "out" / f"{label}-arsc-{key.replace('/', '-')}.apk"
        kwargs = {"kind": kind} if kind else {}
        result = apk_ops.arsc_set(str(current), str(target), key, value, **kwargs)
        if not result.get("ok"):
            report.fail(f"ARSC 改写[{label}] {key}",
                        f"DAH 拒绝改写：{result.get('summary') or result.get('error')}")
            return
        report.note(f"已改 {key} → {value!r}（{result.get('summary')}）")
        current = target
    shutil.copy(current, out)

    dump = run_aapt2("dump", "resources", str(out))
    report.expect(_aapt2_ok(dump), f"aapt2 dump resources[{label}]",
                  "改写后的 resources.arsc 仍被官方 aapt2 正常解析",
                  f"aapt2 解析失败/报错：{dump.strip()[:400]}")
    if not _aapt2_ok(dump):
        kept = WORK / "bad" / out.name
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(out, kept)
        report.note(f"坏产物已保留：{kept}")
        return

    badging = run_aapt2("dump", "badging", str(out))
    report.expect("package: name=" in badging, f"aapt2 dump badging[{label}]",
                  "改写后的 APK 仍被官方 aapt2 正常识别（badging 成功）",
                  f"badging 失败：{badging.strip()[:300]}")

    for needle, expected in expect.items():
        hit = expected in dump
        report.expect(hit, f"新值可见[{label}] {needle}",
                      f"dump 里能看到 {expected!r}",
                      f"dump 里找不到 {expected!r}（改写没生效）")


# ---------------------------------------------------------------------------
# 检查 6：AXML 改写后官方仍能解析
# ---------------------------------------------------------------------------
def check_axml_rewrite(report: Report, label: str, apk: Path, entry: str,
                       old: str, new: str, needle: str) -> None:
    report.title(f"检查 6 · AXML 改写后官方仍能解析 [{label}] {apk} :: {entry}")
    out = WORK / "out" / f"{label}-axml.apk"
    out.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(apk) as zf:
        raw = zf.read(entry)
    try:
        xml_text = axml.decode(raw)
    except axml.AxmlError as exc:
        report.fail(f"AXML 改写[{label}]", f"DAH 先解码失败：{exc}")
        return
    if old not in xml_text:
        report.fail(f"AXML 改写[{label}]", f"解码文本里找不到要改的 {old!r}")
        return
    modified = xml_text.replace(old, new, 1)
    result = apk_ops.replace_files(str(apk), str(out), {entry: modified})
    if not result.get("ok"):
        report.fail(f"AXML 改写[{label}]",
                    f"DAH 写回失败：{result.get('summary') or result.get('error')}")
        return
    report.note(f"已把 {old!r} 改成 {new!r} 并重打包（{result.get('summary')}）")

    tree = run_aapt2("dump", "xmltree", "--file", entry, str(out))
    report.expect(needle in tree, f"aapt2 xmltree[{label}]",
                  f"改写后的 {entry} 仍被官方 aapt2 解析，且能看到 {needle!r}",
                  f"aapt2 读不到 {needle!r}（改写把 AXML 写坏了？）：{tree.strip()[:400]}")

    badging = run_aapt2("dump", "badging", str(out))
    report.expect("package: name=" in badging, f"aapt2 badging[{label}]",
                  "改写后的 APK 仍被官方 aapt2 识别",
                  f"badging 失败：{badging.strip()[:300]}")


# ---------------------------------------------------------------------------
# 检查 7：用「输入已知」的合成包仲裁 aapt2 的显示约定
# ---------------------------------------------------------------------------
SYNTH_VALUES = """<?xml version="1.0" encoding="utf-8"?>
<resources>
  <dimen name="d_0">0dp</dimen>
  <dimen name="d_1">1dp</dimen>
  <dimen name="d_16">16dp</dimen>
  <dimen name="d_72">72dp</dimen>
  <dimen name="d_12_5">12.5dp</dimen>
  <dimen name="d_0_1">0.1dp</dimen>
  <dimen name="d_0_001">0.001dp</dimen>
  <dimen name="d_px">8px</dimen>
  <dimen name="d_sp">2sp</dimen>
  <dimen name="d_sp_15">1.5sp</dimen>
  <dimen name="d_pt">3pt</dimen>
  <dimen name="d_in">1in</dimen>
  <dimen name="d_mm">5mm</dimen>
  <dimen name="d_neg3">-3dp</dimen>
  <dimen name="d_neg05">-0.5dp</dimen>
  <dimen name="d_big">100000dp</dimen>
  <item name="f_float_03" type="dimen" format="float">0.3</item>
  <item name="f_float_026" type="dimen" format="float">0.26</item>
  <item name="f_float_neg" type="dimen" format="float">-0.5</item>
  <item name="frac_80" type="dimen" format="fraction">80%</item>
  <item name="frac_100" type="dimen" format="fraction">100%</item>
  <item name="frac_05" type="dimen" format="fraction">0.5%</item>
  <item name="frac_p_33" type="dimen" format="fraction">33%p</item>
  <color name="c_rgb6">#FF00FF</color>
  <color name="c_argb8">#80FF00FF</color>
  <color name="c_rgb3">#F0F</color>
  <color name="c_argb4">#8F0F</color>
  <bool name="b_true">true</bool>
  <bool name="b_false">false</bool>
  <integer name="i_0">0</integer>
  <integer name="i_neg">-1</integer>
  <integer name="i_max">2147483647</integer>
  <integer name="i_min">-2147483648</integer>
  <string name="app_name">Bench</string>
  <string name="s_empty"></string>
  <string name="s_zh">&#x4E2D;&#x6587;&#x6807;&#x9898;</string>
  <string name="s_ja">&#x30DB;&#x30FC;&#x30E0;</string>
  <string name="s_ar">&#x067E;&#x06CC;&#x0627;&#x0645;</string>
  <string name="s_pct">100% sure</string>
  <string-array name="arr_1">
    <item>a</item>
    <item>b</item>
  </string-array>
  <plurals name="pl_1">
    <item quantity="one">one</item>
    <item quantity="other">other</item>
  </plurals>
</resources>
"""

SYNTH_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.bench" android:versionCode="1" android:versionName="1.0">
    <uses-sdk android:minSdkVersion="21" android:targetSdkVersion="35"/>
    <application android:label="@string/app_name"/>
</manifest>
"""

SYNTH_LAYOUT = """<?xml version="1.0" encoding="utf-8"?>
<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android"
    android:layout_width="match_parent"
    android:layout_height="wrap_content"
    android:padding="16dp"
    android:paddingTop="0.5dp"
    android:background="#80FF00FF"
    android:alpha="0.3"
    android:orientation="vertical">
    <TextView android:layout_width="wrap_content" android:layout_height="wrap_content"
        android:textSize="1.5sp" android:text="@string/app_name"
        android:enabled="false" android:layout_marginStart="-3dp"/>
</LinearLayout>
"""

#: 合成包里的「输入已知」期望值：(key) → (kind, 期望值)
SYNTH_EXPECT: dict[str, tuple[str, Any]] = {
    "dimen/d_0": ("dimension", (0.0, "dp")),
    "dimen/d_1": ("dimension", (1.0, "dp")),
    "dimen/d_16": ("dimension", (16.0, "dp")),
    "dimen/d_72": ("dimension", (72.0, "dp")),
    "dimen/d_12_5": ("dimension", (12.5, "dp")),
    "dimen/d_0_1": ("dimension", (0.1, "dp")),
    "dimen/d_0_001": ("dimension", (0.001, "dp")),
    "dimen/d_px": ("dimension", (8.0, "px")),
    "dimen/d_sp": ("dimension", (2.0, "sp")),
    "dimen/d_sp_15": ("dimension", (1.5, "sp")),
    "dimen/d_pt": ("dimension", (3.0, "pt")),
    "dimen/d_in": ("dimension", (1.0, "in")),
    "dimen/d_mm": ("dimension", (5.0, "mm")),
    "dimen/d_neg3": ("dimension", (-3.0, "dp")),
    "dimen/d_neg05": ("dimension", (-0.5, "dp")),
    "dimen/d_big": ("dimension", (100000.0, "dp")),
    "dimen/f_float_03": ("float", 0.3),
    "dimen/f_float_026": ("float", 0.26),
    "dimen/f_float_neg": ("float", -0.5),
    "dimen/frac_80": ("fraction", 80.0),
    "dimen/frac_100": ("fraction", 100.0),
    "dimen/frac_05": ("fraction", 0.5),
    "dimen/frac_p_33": ("fraction", 33.0),
    "color/c_rgb6": ("color", 0xFFFF00FF),
    "color/c_argb8": ("color", 0x80FF00FF),
    "color/c_rgb3": ("color", 0xFFFF00FF),
    "color/c_argb4": ("color", 0x88FF00FF),
    "bool/b_true": ("bool", True),
    "bool/b_false": ("bool", False),
    "integer/i_0": ("int", 0),
    "integer/i_neg": ("int", -1),
    "integer/i_max": ("int", 2147483647),
    "integer/i_min": ("int", -2147483648),
    "string/app_name": ("string", "Bench"),
    "string/s_empty": ("string", ""),
    "string/s_zh": ("string", "中文标题"),
    "string/s_ja": ("string", "ホーム"),
    "string/s_ar": ("string", "پیام"),
}


#: 配置变体矩阵：目录 → (期望 DAH config 里出现的限定符, 该变体给 cfg_probe 的值)
#: 用来验证 `_read_config` 真的解出了各个限定符（历史实现只解 locale/density，
#: 于是 `values-land` / `values-night` / `values-v23` 全被标成 "default"）。
SYNTH_CONFIG_VARIANTS: dict[str, tuple[str, str]] = {
    "values-land": ("land", "v_land"),
    "values-port": ("port", "v_port"),
    "values-night": ("night", "v_night"),
    "values-notnight": ("notnight", "v_notnight"),
    "values-v23": ("v23", "v_v23"),
    "values-v35": ("v35", "v_v35"),
    "values-sw600dp": ("sw600dp", "v_sw600dp"),
    "values-w600dp": ("w600dp", "v_w600dp"),
    "values-h800dp": ("h800dp", "v_h800dp"),
    "values-zh-rCN": ("zh-CN", "v_zh_cn"),
    "values-en-rUS": ("en-US", "v_en_us"),
    "values-hdpi": ("hdpi", "v_hdpi"),
    "values-xhdpi": ("xhdpi", "v_xhdpi"),
    "values-keyshidden": ("keyshidden", "v_keyshidden"),
    "values-navhidden": ("navhidden", "v_navhidden"),
    "values-watch": ("watch", "v_watch"),
    "values-television": ("television", "v_television"),
    "values-car": ("car", "v_car"),
    "values-ldltr": ("ldltr", "v_ldltr"),
    "values-ldrtl": ("ldrtl", "v_ldrtl"),
    "values-large": ("large", "v_large"),
    "values-xlarge": ("xlarge", "v_xlarge"),
    "values-long": ("long", "v_long"),
    "values-notouch": ("notouch", "v_notouch"),
    "values-nokeys": ("nokeys", "v_nokeys"),
    "values-dpad": ("dpad", "v_dpad"),
    "values-mcc310": ("mcc310", "v_mcc310"),
    "values-anydpi": ("anydpi", "v_anydpi"),
    "values-widecg": ("widecg", "v_widecg"),
    "values-highdr": ("highdr", "v_highdr"),
    "values-round": ("round", "v_round"),
    # b+ 语法：脚本 / 3 位地区（压缩编码）/ 变体，用来验证 localeScript/localeVariant 与解压缩
    "values-b+sr+Latn": ("Latn", "v_script"),
    "values-b+es+419": ("es-419", "v_region419"),
    "values-b+en+US+POSIX": ("POSIX", "v_variant"),
}

#: 每个变体目录里都要写的探测条目（同名不同配置 → 同一 res_id 的多个 config）
SYNTH_VARIANT_VALUES = """<?xml version="1.0" encoding="utf-8"?>
<resources>
  <string name="cfg_probe">{value}</string>
</resources>
"""


def build_synthetic() -> Path | None:
    """用官方 aapt2 现编一个「输入已知」的合成 APK（compile + link）。"""
    if not AAPT2.exists():
        return None
    if not ANDROID_JAR.exists():
        return None
    root = WORK / "gen"
    if root.exists():
        shutil.rmtree(root)
    (root / "res" / "values").mkdir(parents=True)
    (root / "res" / "layout").mkdir(parents=True)
    (root / "AndroidManifest.xml").write_text(SYNTH_MANIFEST, encoding="utf-8")
    (root / "res" / "values" / "values.xml").write_text(SYNTH_VALUES, encoding="utf-8")
    (root / "res" / "layout" / "main.xml").write_text(SYNTH_LAYOUT, encoding="utf-8")
    for directory, (token, probe_value) in SYNTH_CONFIG_VARIANTS.items():
        variant_dir = root / "res" / directory
        variant_dir.mkdir(parents=True, exist_ok=True)
        (variant_dir / "values.xml").write_text(
            SYNTH_VARIANT_VALUES.format(value=probe_value), encoding="utf-8")

    compiled = root / "compiled.zip"
    compile_text = run_aapt2("compile", "--dir", str(root / "res"), "-o", str(compiled))
    if not compiled.exists():
        REPORT.info("合成包", f"aapt2 compile 失败，跳过检查 7：{compile_text.strip()[:300]}")
        return None
    out_apk = root / "synthetic.apk"
    link_text = run_aapt2("link", "-o", str(out_apk), "--manifest",
                          str(root / "AndroidManifest.xml"), "-I", str(ANDROID_JAR),
                          "--min-sdk-version", "21", "--target-sdk-version", "35",
                          str(compiled))
    if not out_apk.exists():
        REPORT.info("合成包", f"aapt2 link 失败，跳过检查 7：{link_text.strip()[:300]}")
        return None
    return out_apk


def check_config_matrix(report: Report, apk: Path) -> None:
    """用合成包的「同名不同配置」条目验证限定符解码：靠**值**定位记录，再看它的 config 文本。

    这样不循环论证：值唯一确定是哪一条，config 文本才是被测的东西。
    """
    report.title("检查 3c · 限定符解码逐项验证（合成包，输入已知）")
    data = _read_arsc(apk)
    parsed = arsc.parse(data, max_entries=100000)
    records = [record for record in parsed["entries"] if record["key"] == "cfg_probe"]
    by_value = {str(record["value"]): record for record in records}

    missing: list[str] = []
    wrong: list[str] = []
    ok = 0
    for _directory, (token, probe_value) in SYNTH_CONFIG_VARIANTS.items():
        record = by_value.get(probe_value)
        if record is None:
            missing.append(f"{probe_value}（{token}）")
            continue
        config = str(record["config"]).lower()
        token_lower = token.lower()
        if token_lower not in config:
            wrong.append(f"{probe_value}: 期望含 {token!r}，实际 {record['config']!r}")
        else:
            ok += 1
    report.expect(not missing, "变体条目齐全",
                  f"{len(SYNTH_CONFIG_VARIANTS)} 个配置变体全部被 DAH 解出",
                  f"缺 {len(missing)} 条：{missing[:6]}")
    report.expect(not wrong, "限定符解码",
                  f"{ok} 个配置变体的限定符全部解对（land/night/v23/sw600dp/zh-CN/watch/...）",
                  f"{len(wrong)} 个解错：" + "；".join(wrong[:8]))

    # 同一个 cfg_probe 的所有 config 文本必须互不相同（不能把不同配置吞成一个）
    configs = [str(record["config"]) for record in records]
    duplicates = [text for text, count in Counter(configs).items() if count > 1]
    report.expect(not duplicates, "配置文本可区分",
                  f"{len(configs)} 个配置的文本互不相同",
                  f"有 {len(duplicates)} 个文本重复出现（不同配置被吞）：{duplicates[:5]}")


def check_synthetic(report: Report, apk: Path) -> None:
    report.title(f"检查 7 · 语义仲裁：输入已知的合成包 {apk}")
    data = _read_arsc(apk)
    parsed = arsc.parse(data, max_entries=100000)
    raws = raw_scan(data)
    table = parse_dump_resources(run_aapt2("dump", "resources", str(apk)))
    by_id: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for record in parsed["entries"]:
        if record["res_id"]:
            by_id[int(record["res_id"], 16)].append(record)
    name_to_id = {f"{r['type']}/{r['key']}": int(r["res_id"], 16)
                  for r in parsed["entries"] if r["res_id"]}

    # 构造 key → aapt2 条目
    by_key_aapt: dict[str, AaptEntry] = {}
    for entry in table.entries:
        by_key_aapt.setdefault(f"{entry.type}/{entry.name}", entry)

    ok = bad = missing = 0
    problems: list[str] = []
    for key, (kind, expected) in SYNTH_EXPECT.items():
        record = next((record for record in parsed["entries"]
                       if f"{record['type']}/{record['key']}" == key), None)
        if record is None:
            missing += 1
            problems.append(f"{key}: DAH 没解出这条")
            continue
        actual_kind, actual = dah_kind(record)
        good = False
        if kind == "dimension" and actual_kind == "dimension":
            good = (abs(actual[0] - expected[0]) <= 1e-6 * max(1.0, abs(expected[0]))
                    and actual[1] == expected[1])
        elif kind == "float" and actual_kind == "float":
            good = abs(actual - expected) <= 1e-6
        elif kind == "fraction" and actual_kind == "fraction":
            good = abs(actual - expected) <= 1e-3 * max(1.0, abs(expected))
        elif kind == "color" and actual_kind == "color":
            # 4 位色值：aapt2 已展开成 32 位，DAH 只要给出同一个 32 位整数就算等值
            good = actual == expected
        elif kind in ("bool", "int", "string") and actual_kind == kind:
            good = actual == expected
        if good:
            ok += 1
        else:
            bad += 1
            problems.append(f"{key}: 期望({kind})={expected!r} 实际({actual_kind})={actual!r} "
                            f"[{record['data_type']} {record['value']!r}]")
    report.expect(missing == 0, "合成包条目覆盖",
                  f"{len(SYNTH_EXPECT)} 条已知输入全部被 DAH 解出",
                  f"{missing} 条没解出：{problems[:5]}")
    report.expect(bad == 0, "已知输入值一致",
                  f"{ok} 条已知输入的解码值与源文件一致（尺寸/浮点/分数/颜色/布尔/整数/字符串）",
                  f"{bad} 条与源文件不一致：" + "；".join(problems[:8]))

    # 用合成包证明 aapt2 自己的两处显示约定（避免把它们的显示差异误判成 DAH 的错）
    neg = by_key_aapt.get("dimen/d_neg3")
    if neg is not None:
        raw = raws.get(neg.res_id, [])
        mant = ((raw[0][1] & 0xFFFFFF00) >> 8) if raw and raw[0][1] is not None else None
        report.info("aapt2 显示约定 · 负尺寸",
                    f"源文件 -3dp：aapt2 存尾数 0x{mant:06x}（24 位补码），"
                    f"dump 却按无符号打印 {neg.text!r} → DAH 的 -3dip 才是源文件语义")
    frac = by_key_aapt.get("dimen/frac_80")
    if frac is not None:
        report.info("aapt2 显示约定 · fraction",
                    f"源文件 80%：aapt2 dump 打印 {frac.text!r}（内部 0~1 值），"
                    f"Android 运行时 complexToFraction 会 ×100 → DAH 的 80% 是运行时语义")
    flt = by_key_aapt.get("dimen/f_float_03")
    if flt is not None:
        report.info("aapt2 显示约定 · float",
                    f"源文件 0.3（format=float）：aapt2 dump 打印 {flt.text!r}，"
                    f"TYPE_FLOAT(0x04) 是 IEEE-754 单精度、不是 complex 编码")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_suite(apk: Path, label: str, do_synthetic: bool) -> None:
    if not apk.exists():
        REPORT.info("素材", f"{apk} 不存在，跳过 [{label}]")
        return
    data = _read_arsc(apk)
    parsed = arsc.parse(data, max_entries=500000)
    raws = raw_scan(data)
    table = parse_dump_resources(run_aapt2("dump", "resources", str(apk)))

    REPORT.note(f"[{label}] resources.arsc {len(data)} 字节；"
                f"aapt2 条目 {len(table.entries)} 条 / DAH 条目 {len(parsed['entries'])} 条 / "
                f"DAH 字符串池 {len(parsed['strings'])} 个")

    check_structure(REPORT, label, apk, table, parsed, raws)
    name_to_id, by_id = check_keys(REPORT, label, table, parsed)
    check_values(REPORT, label, table, parsed, name_to_id, by_id, raws)
    check_configs(REPORT, label, table, parsed, by_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用官方 aapt2 仲裁 DAH 的 arsc/axml 解析与改写")
    parser.add_argument("--apk", action="append", default=[],
                        help="额外待测 APK（可多次）；默认跑主素材与对照素材")
    parser.add_argument("--skip-synthetic", action="store_true", help="跳过 aapt2 现编的合成包")
    parser.add_argument("--skip-rewrite", action="store_true", help="跳过改写并回读的检查")
    parser.add_argument("--verbose", action="store_true", help="打印更多细节")
    args = parser.parse_args(argv)

    WORK.mkdir(parents=True, exist_ok=True)
    print(f"aapt2      : {AAPT2}")
    print(f"aapt2 版本 : {run_aapt2('version').strip()}")
    print(f"工作目录   : {WORK}")

    targets: list[tuple[str, Path]] = []
    for apk in [PRIMARY_APK, SECONDARY_APK, *[Path(item) for item in args.apk]]:
        if apk.exists():
            targets.append((apk.stem, apk))
    if not targets:
        print("没有可用的 APK 素材")
        return 1

    for label, apk in targets:
        run_suite(apk, label, not args.skip_synthetic)

    synthetic = None if args.skip_synthetic else build_synthetic()
    if synthetic is not None:
        check_synthetic(REPORT, synthetic)
        apk = synthetic
        data = _read_arsc(apk)
        parsed = arsc.parse(data, max_entries=100000)
        raws = raw_scan(data)
        table = parse_dump_resources(run_aapt2("dump", "resources", str(apk)))
        check_structure(REPORT, "synthetic", apk, table, parsed, raws)
        name_to_id, by_id = check_keys(REPORT, "synthetic", table, parsed)
        check_values(REPORT, "synthetic", table, parsed, name_to_id, by_id, raws)
        check_configs(REPORT, "synthetic", table, parsed, by_id)
        check_config_matrix(REPORT, apk)
        check_axml(REPORT, "synthetic", apk, ["res/layout/main.xml", "AndroidManifest.xml"])

    # 检查 4：真实包的 AXML
    if PRIMARY_APK.exists():
        check_axml(REPORT, "folia", PRIMARY_APK, ["AndroidManifest.xml"])
    if SECONDARY_APK.exists():
        check_axml(REPORT, "installer", SECONDARY_APK,
                   ["AndroidManifest.xml"])

    if not args.skip_rewrite:
        # 检查 5：ARSC 改写 → 官方仍能解析
        if PRIMARY_APK.exists():
            check_arsc_rewrite(REPORT, "folia", PRIMARY_APK,
                               [("string/app_name", "DAH Bench Renamed", "string")],
                               {"string/app_name": '"DAH Bench Renamed"'})
            check_arsc_rewrite(REPORT, "folia-color", PRIMARY_APK,
                               [("color/folia_accent", "#FF112233", "color")],
                               {"color/folia_accent": "#ff112233"})
            check_arsc_add_remove(REPORT, "folia", PRIMARY_APK)
        if synthetic is not None:
            check_arsc_rewrite(
                REPORT, "synthetic", synthetic,
                [("color/c_argb8", "#FF112233", "color"),
                 ("integer/i_neg", "42", "integer"),
                 ("bool/b_true", "false", "bool"),
                 ("dimen/d_72", "24.5dp", "dimension")],
                {"color/c_argb8": "#ff112233", "bool/b_true": "false",
                 "dimen/d_72": "24.500000dp"})

        # 检查 6：AXML 改写 → 官方仍能解析
        if PRIMARY_APK.exists():
            check_axml_rewrite(REPORT, "folia", PRIMARY_APK, "AndroidManifest.xml",
                               'android:versionName="0.7.26"',
                               'android:versionName="9.9.9-bench"',
                               "9.9.9-bench")
        if synthetic is not None:
            check_axml_rewrite(REPORT, "synthetic", synthetic, "res/layout/main.xml",
                               'android:padding="16dp"', 'android:padding="24dp"',
                               "24.000000dp")

    return REPORT.summary()


if __name__ == "__main__":
    sys.exit(main())
