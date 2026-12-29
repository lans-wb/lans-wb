#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""bench_dex_androguard.py —— 用 androguard 4.1.4 作仲裁器交叉验证 DAH 的 DEX 解析/交叉引用。

目的：找出 DAH `dah/apk/dex.py` 的**假结果**（数量错、偏移错、引用漏/多）。

运行（必须先设 PYTHONPATH 指向隔离的仲裁库目录，避免污染主环境）：

    $env:PYTHONPATH='<repo-root>\\data\\tools\\oracle\\pylibs'
    & '<slm2-root>\\.venv\\Scripts\\python.exe' <repo-root>\\scripts\\bench_dex_androguard.py

覆盖（每条打印 [PASS]/[FAIL]/[INFO]）：
  C1  头部计数对账（类数 / method_ids / string_ids / field_ids）
  C2  类清单 + 逐条字符串表 + superclass/source/字段清单对账
  C3  每类方法数与字段数对账（全量 37 个类）
  C4  ★code_off / insns_size / registers_size 对账（全量 135 个已编码方法）
  C5  ★字符串引用对账（find_string_refs / apk-dex-refs）
  C6  ★调用点对账（find_callers / apk-dex-callers）
  C7  指令摘要对账（method_insns / apk-dex-insns），逐条比单元偏移与 opcode
  C8  健壮性：截断/损坏 dex 必须明确异常或 ok=False（含分比例截断扫描）
  C9  公开入口冒烟：toolgroup.dispatch 的 6 个 apk-dex* 子命令（解析真实文本输出）

退出码：有 FAIL -> 1，否则 0。
"""
from __future__ import annotations

import re
import sys
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

APK = Path(r"<sample-apk-dir>\2\apk\FoliaMobile-v0.7.26.apk")
DEX_ENTRY = "classes.dex"

try:  # 让中文在 CP936 控制台也不炸
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass


# --------------------------------------------------------------------------- #
# 报告器
# --------------------------------------------------------------------------- #
class Reporter:
    def __init__(self) -> None:
        self.n_pass = 0
        self.n_fail = 0
        self.n_info = 0
        self.fails: list[str] = []

    def ok(self, cid: str, msg: str) -> None:
        self.n_pass += 1
        print(f"[PASS] {cid} {msg}")

    def bad(self, cid: str, msg: str) -> None:
        self.n_fail += 1
        self.fails.append(f"{cid} {msg}")
        print(f"[FAIL] {cid} {msg}")

    def info(self, cid: str, msg: str) -> None:
        self.n_info += 1
        print(f"[INFO] {cid} {msg}")

    def verdict(self, cid: str, cond: bool, pass_msg: str, fail_msg: str) -> None:
        (self.ok if cond else self.bad)(cid, pass_msg if cond else fail_msg)


REP = Reporter()


def head(title: str) -> None:
    print("")
    print("=" * 78)
    print(title)
    print("=" * 78)


# --------------------------------------------------------------------------- #
# 描述符 → Java 可读名（按 DEX 类型语法独立实现，不复用被测模块）
# --------------------------------------------------------------------------- #
_PRIM = {"V": "void", "Z": "boolean", "B": "byte", "S": "short", "C": "char",
         "I": "int", "J": "long", "F": "float", "D": "double"}


def desc_to_java(desc: str) -> str:
    if not desc:
        return ""
    dims = 0
    while desc.startswith("["):
        dims += 1
        desc = desc[1:]
    if desc in _PRIM:
        base = _PRIM[desc]
    elif desc.startswith("L") and desc.endswith(";"):
        base = desc[1:-1].replace("/", ".")
    else:
        base = desc
    return base + "[]" * dims


def split_param_types(text: str) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        start = i
        while i < n and text[i] == "[":
            i += 1
        if i < n and text[i] == "L":
            j = text.find(";", i)
            i = (j + 1) if j >= 0 else n
        elif i < n:
            i += 1
        out.append(text[start:i])
    return [item for item in out if item]


def proto_readable(proto: str) -> str:
    """'(Ljava/lang/String;I)V' -> '(java.lang.String, int)void'。"""
    proto = (proto or "").replace(" ", "")
    if not proto.startswith("("):
        return ""
    depth = 0
    end = -1
    for i, ch in enumerate(proto):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return ""
    params = split_param_types(proto[1:end])
    ret = proto[end + 1:]
    return "(" + ", ".join(desc_to_java(p) for p in params) + ")" + desc_to_java(ret)


def java_to_desc(name: str) -> str:
    return "L" + name.replace(".", "/") + ";"


# --------------------------------------------------------------------------- #
# 载入素材 / 静音
# --------------------------------------------------------------------------- #
def load_blob() -> bytes:
    with zipfile.ZipFile(APK) as zf:
        return zf.read(DEX_ENTRY)


def silence_androguard() -> None:
    try:
        from loguru import logger
        logger.remove()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 仲裁器：androguard 侧真值
# --------------------------------------------------------------------------- #
INVOKE_METHOD_OPS = frozenset(
    list(range(0x6E, 0x73)) + list(range(0x74, 0x79)) + [0xFA, 0xFB])
CONST_STRING_OPS = frozenset((0x1A, 0x1B))


def _safe_ref(ins) -> int | None:
    """取指令的常量池索引；不是引用指令时返回 None。

    androguard 的命名有误导性：`get_ref_kind()` 对 21c/35c/3rc 返回的是 **BBBB（池下标）**，
    不是「类型」。这里只当池下标用，并做范围校验。
    """
    try:
        return int(ins.get_ref_kind())
    except Exception:  # noqa: BLE001
        return None


def sweep_code(code) -> list[dict]:
    """线性扫描一个 code_item → 指令列表（含 16 位单元偏移）。"""
    out: list[dict] = []
    byte_off = 0
    for ins in code.get_bc().get_instructions():
        length = int(ins.get_length())
        out.append({
            "unit_off": byte_off // 2,
            "op": int(ins.get_op_value()),
            "name": str(ins.get_name()),
            "ref": _safe_ref(ins),
            "units": length // 2,
        })
        byte_off += length
    return out


class Oracle:
    def __init__(self, blob: bytes) -> None:
        from androguard.core.dex import DEX

        self.d = DEX(blob)
        self.header = self.d.header

        self.strings: list[str] = []
        for item in self.d.get_strings():
            try:
                self.strings.append(str(item.get()))
            except Exception:  # noqa: BLE001
                self.strings.append(str(item))

        self.method_ids: list[dict] = []
        for mi in self.d.get_methods():
            try:
                proto = mi.get_real_descriptor()
            except Exception:  # noqa: BLE001
                proto = str(mi.get_descriptor()).replace(" ", "")
            self.method_ids.append({
                "class": mi.get_class_name(), "name": mi.get_name(), "proto": proto})

        self.fields = self.d.get_fields()

        self.classes: list[dict] = []
        self.methods: list[dict] = []
        for c in self.d.get_classes():
            cdesc = c.get_name()
            cd = c.get_class_data()
            methods: list[dict] = []
            for em in (cd.get_methods() if cd is not None else []):
                try:
                    proto = em.get_descriptor().replace(" ", "")
                except Exception:  # noqa: BLE001
                    proto = ""
                rec = {
                    "class": cdesc, "name": em.get_name(), "proto": proto,
                    "method_idx": em.get_method_idx(), "code_off": em.get_code_off(),
                    "flags": em.get_access_flags_string(),
                    "insns_size": None, "registers_size": None,
                    "insns": [], "error": "",
                }
                code = em.get_code()
                if code is not None:
                    rec["insns_size"] = code.get_insns_size()
                    try:
                        rec["registers_size"] = code.get_registers_size()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        rec["insns"] = sweep_code(code)
                    except Exception as exc:  # noqa: BLE001
                        rec["error"] = type(exc).__name__ + ": " + str(exc)[:160]
                methods.append(rec)
                self.methods.append(rec)

            fields: list[dict] = []
            for ef in (cd.get_fields() if cd is not None else []):
                try:
                    ftype = ef.get_descriptor()
                except Exception:  # noqa: BLE001
                    ftype = ""
                fields.append({"name": ef.get_name(), "type": ftype,
                               "flags": ef.get_access_flags_string()})
            try:
                superclass = c.get_superclassname() or ""
            except Exception:  # noqa: BLE001
                superclass = ""
            # 注意：androguard 的 get_source() 返回**反编译的 Java 源码**，
            # 不是 class_def 里的 source_file 字符串；正确接口是 get_source_file_idx()。
            source = ""
            try:
                src_idx = c.get_source_file_idx()
                if isinstance(src_idx, int) and 0 <= src_idx < len(self.strings):
                    source = self.strings[src_idx]
            except Exception:  # noqa: BLE001
                source = ""
            self.classes.append({"class": cdesc, "methods": methods, "fields": fields,
                                 "superclass": superclass, "source": source})

        self.string_uses: dict[int, set[tuple]] = defaultdict(set)
        self.method_calls: dict[int, set[tuple]] = defaultdict(set)
        n_strings = len(self.strings)
        n_mids = len(self.method_ids)
        for rec in self.methods:
            if rec["error"] or not rec["insns"]:
                continue
            cjava = desc_to_java(rec["class"])
            for ins in rec["insns"]:
                idx = ins["ref"]
                if idx is None:
                    continue
                if ins["op"] in CONST_STRING_OPS:
                    if 0 <= idx < n_strings:
                        self.string_uses[idx].add((cjava, rec["name"], ins["unit_off"]))
                elif ins["op"] in INVOKE_METHOD_OPS:
                    if 0 <= idx < n_mids:
                        self.method_calls[idx].add((cjava, rec["name"], ins["unit_off"]))

    # -- 便捷视图 --
    def callee_text(self, idx: int) -> str:
        mi = self.method_ids[idx]
        return f"{mi['class']}->{mi['name']}{mi['proto']}"

    def expected_refs(self, needle: str) -> set[tuple]:
        folded = needle.casefold()
        hits = {i for i, text in enumerate(self.strings) if folded in text.casefold()}
        out: set[tuple] = set()
        for idx in hits:
            out |= self.string_uses.get(idx, set())
        return out

    def expected_callers(self, method_idx: int) -> set[tuple]:
        return set(self.method_calls.get(method_idx, set()))

    def proto_for(self, class_java: str, method: str, insn_off: int) -> str:
        desc = java_to_desc(class_java)
        for rec in self.methods:
            if rec["class"] != desc or rec["name"] != method:
                continue
            return rec["proto"]
        return ""

    def find_expected_classes(self, needle: str) -> set[str]:
        """复刻 find() 的文档语义：类名命中，或方法名命中。"""
        folded = needle.casefold()
        out: set[str] = set()
        for cls in self.classes:
            java = (desc_to_java(cls["class"]) or "").casefold()
            desc = cls["class"].casefold()
            if folded in java or folded in desc:
                out.add(cls["class"])
                continue
            for rec in cls["methods"]:
                if folded in rec["name"].casefold():
                    out.add(cls["class"])
                    break
        return out


# --------------------------------------------------------------------------- #
# C1 头部计数
# --------------------------------------------------------------------------- #
def check_header(oracle: Oracle, dex_module, blob: bytes) -> None:
    head("C1 头部计数对账（DAH vs androguard）")
    summary = dex_module.summarize(blob)
    og = {
        "classes": len(oracle.d.get_classes()),
        "method_ids": len(oracle.d.get_methods()),
        "string_ids": len(oracle.strings),
        "field_ids": len(oracle.fields),
    }
    dah = {
        "classes": summary["classes"],
        "method_ids": summary["methods"],
        "string_ids": summary["strings"],
        "field_ids": summary["fields"],
    }
    diffs = [f"{k}: DAH={dah[k]} og={og[k]}" for k in og if og[k] != dah[k]]
    REP.verdict(
        "C1", not diffs,
        f"4 项计数全部相等：类 {dah['classes']} / method_ids {dah['method_ids']} / "
        f"string_ids {dah['string_ids']} / field_ids {dah['field_ids']}",
        "计数不一致 -> " + "; ".join(diffs) + f"（DAH={dah} og={og}）",
    )
    h = oracle.header
    REP.info(
        "C1b",
        f"types DAH={summary['types']} og.header={h.type_ids_size}；"
        f"protos DAH={summary['protos']} og.header={h.proto_ids_size}"
        "（androguard 4.1.4 无 get_types()/get_protos()，此项非独立同源，仅供参考）",
    )
    REP.verdict(
        "C1c",
        summary.get("method_total") == len(oracle.methods),
        f"summarize() 的 method_total={summary.get('method_total')} == 已编码方法数 "
        f"{len(oracle.methods)}（method_ids {len(oracle.method_ids)} 里有 "
        f"{len(oracle.method_ids) - len(oracle.methods)} 个是外部引用）",
        f"method_total={summary.get('method_total')} 与实际已编码方法数 "
        f"{len(oracle.methods)} 不等",
    )


# --------------------------------------------------------------------------- #
# C2 类清单 / 字符串表 / 类元数据
# --------------------------------------------------------------------------- #
def check_class_list(oracle: Oracle, dah_classes: list[dict], dah_dex) -> None:
    head("C2 类清单 + 字符串表 + 类元数据对账")
    dah_set = {item["dex_class"] for item in dah_classes}
    og_set = {item["class"] for item in oracle.classes}
    missing = sorted(og_set - dah_set)
    extra = sorted(dah_set - og_set)
    REP.verdict(
        "C2", not missing and not extra and len(dah_set) == len(og_set),
        f"{len(og_set)} 个类，集合完全相等（缺失 0 / 多余 0）",
        f"类清单不一致：DAH {len(dah_set)} / og {len(og_set)}；"
        f"缺失 {len(missing)} {missing[:5]}；多余 {len(extra)} {extra[:5]}",
    )

    bad = []
    for i in range(len(oracle.strings)):
        got, want = dah_dex.string(i), oracle.strings[i]
        if got != want:
            bad.append((i, got, want))
            if len(bad) >= 10:
                break
    REP.verdict(
        "C2b", not bad,
        f"{len(oracle.strings)} 条字符串逐条相同（含 MUTF-8 解码与 string_ids 顺序）",
        f"{len(bad)} 条字符串不一致，前几个：" + "; ".join(
            f"[{i}] DAH={g!r} og={w!r}" for i, g, w in bad[:5]),
    )

    # superclass / source_file
    dah_by_desc = {item["dex_class"]: item for item in dah_classes}
    sup_bad, src_bad = [], []
    for og in oracle.classes:
        item = dah_by_desc.get(og["class"])
        if item is None:
            continue
        if (item["superclass"] or "") != og["superclass"]:
            sup_bad.append((og["class"], item["superclass"], og["superclass"]))
        if (item["source_file"] or "") != og["source"]:
            src_bad.append((og["class"], item["source_file"], og["source"]))
    REP.verdict(
        "C2c", not sup_bad,
        f"{len(oracle.classes)} 个类的 superclass 全部一致",
        f"superclass 不一致 {len(sup_bad)} 个，前 5：{sup_bad[:5]}",
    )
    REP.verdict(
        "C2d", not src_bad,
        f"{len(oracle.classes)} 个类的 source_file 全部一致",
        f"source_file 不一致 {len(src_bad)} 个，前 5：{src_bad[:5]}",
    )


# --------------------------------------------------------------------------- #
# C3 每类方法数 / 字段数
# --------------------------------------------------------------------------- #
def check_member_counts(oracle: Oracle, dah_classes: list[dict]) -> None:
    head("C3 每类方法数与字段数对账（全量）")
    dah_by_desc = {item["dex_class"]: item for item in dah_classes}
    mmis, fmis, total_m, total_f = [], [], 0, 0
    for og in oracle.classes:
        item = dah_by_desc.get(og["class"])
        og_m, og_f = len(og["methods"]), len(og["fields"])
        total_m += og_m
        total_f += og_f
        dah_m = item["method_count"] if item else None
        dah_f = item["field_count"] if item else None
        if dah_m != og_m:
            mmis.append((og["class"], dah_m, og_m))
        if dah_f != og_f:
            fmis.append((og["class"], dah_f, og_f))

    REP.verdict(
        "C3", not mmis,
        f"{len(oracle.classes)} 个类逐个比对，方法数不一致 0 个（合计 {total_m} 个方法）",
        f"方法数不一致 {len(mmis)} 个，前 10：" +
        "; ".join(f"{c}: DAH={d} og={o}" for c, d, o in mmis[:10]),
    )
    REP.verdict(
        "C3b", not fmis,
        f"{len(oracle.classes)} 个类逐个比对，字段数不一致 0 个（合计 {total_f} 个字段）",
        f"字段数不一致 {len(fmis)} 个，前 10：" +
        "; ".join(f"{c}: DAH={d} og={o}" for c, d, o in fmis[:10]),
    )
    total_dah = sum(item["method_count"] for item in dah_classes)
    REP.info("C3c", f"类内方法合计 DAH={total_dah} og={total_m}；"
                    f"method_ids={len(oracle.method_ids)}")

    # 字段名/类型逐条
    fbad = []
    for og in oracle.classes:
        item = dah_by_desc.get(og["class"])
        if item is None:
            continue
        if len(item["fields"]) != len(og["fields"]):
            continue
        for a, b in zip(item["fields"], og["fields"]):
            if a["name"] != b["name"] or a["type"] != b["type"]:
                fbad.append((og["class"], f"{a['name']}:{a['type']}",
                             f"{b['name']}:{b['type']}"))
    REP.verdict(
        "C3d", not fbad,
        f"{total_f} 个字段的名称与类型逐条一致",
        f"字段名称/类型不一致 {len(fbad)} 处，前 5：{fbad[:5]}",
    )


# --------------------------------------------------------------------------- #
# C4 code_off / insns_size / registers_size
# --------------------------------------------------------------------------- #
def check_code_off(oracle: Oracle, dah_classes: list[dict]) -> None:
    head("C4 ★code_off / insns_size / registers_size 对账（全量）")
    dah_by_desc = {item["dex_class"]: item for item in dah_classes}
    bad_off, bad_insns, bad_regs, order_bad = [], [], [], []
    checked = 0
    cat = Counter()

    for og in oracle.classes:
        item = dah_by_desc.get(og["class"])
        if item is None:
            continue
        dah_methods, og_methods = item["methods"], og["methods"]
        if len(dah_methods) != len(og_methods):
            order_bad.append((og["class"], len(dah_methods), len(og_methods)))
            continue
        for a, b in zip(dah_methods, og_methods):
            checked += 1
            if a["name"] != b["name"] or a["proto"].replace(" ", "") != b["proto"]:
                order_bad.append((og["class"], f"{a['name']}{a['proto']}",
                                  f"{b['name']}{b['proto']}"))
                continue
            if a["code_off"] != b["code_off"]:
                bad_off.append((og["class"], b["name"] + b["proto"],
                                a["code_off"], b["code_off"]))
            if b["code_off"]:
                cat["有代码"] += 1
                if a.get("insns_size") != b["insns_size"]:
                    bad_insns.append((og["class"], b["name"] + b["proto"],
                                      a.get("insns_size"), b["insns_size"]))
                if (a.get("registers_size") is not None
                        and b["registers_size"] is not None
                        and a["registers_size"] != b["registers_size"]):
                    bad_regs.append((og["class"], b["name"] + b["proto"],
                                     a["registers_size"], b["registers_size"]))
            else:
                cat["无代码"] += 1
            if b["name"] in ("<init>", "<clinit>"):
                cat["构造器/静态初始化"] += 1

    REP.verdict(
        "C4a", not bad_off,
        f"{checked} 个方法全量比对 code_off，不一致 0 个"
        f"（覆盖：有代码 {cat['有代码']} / 无代码 {cat['无代码']} / "
        f"构造器 {cat['构造器/静态初始化']}）",
        f"{checked} 个方法里 code_off 不一致 {len(bad_off)} 个，前 10：" +
        "; ".join(f"{c}::{n} DAH={a} og={b}" for c, n, a, b in bad_off[:10]),
    )
    REP.verdict(
        "C4b", not bad_insns,
        f"有代码方法的 insns_size 全量一致（{cat['有代码']} 个）",
        f"insns_size 不一致 {len(bad_insns)} 个，前 10：" +
        "; ".join(f"{c}::{n} DAH={a} og={b}" for c, n, a, b in bad_insns[:10]),
    )
    REP.verdict(
        "C4c", not order_bad,
        "每个类的方法顺序/签名与 androguard 逐项对齐（direct 列表在前，virtual 在后）",
        f"{len(order_bad)} 处方法顺序或签名对不上，前 5：{order_bad[:5]}",
    )
    REP.verdict(
        "C4d", not bad_regs,
        f"有代码方法的 registers_size 全量一致（{cat['有代码']} 个）",
        f"registers_size 不一致 {len(bad_regs)} 个，前 10：" +
        "; ".join(f"{c}::{n} DAH={a} og={b}" for c, n, a, b in bad_regs[:10]),
    )


# --------------------------------------------------------------------------- #
# C5 字符串引用
# --------------------------------------------------------------------------- #
def pick_needles(oracle: Oracle, minimum: int = 12) -> list[str]:
    ranked = sorted(oracle.string_uses.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    picked: list[str] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        if len(picked) >= minimum or not text or text in seen:
            return
        if not oracle.expected_refs(text):
            return
        seen.add(text)
        picked.append(text)

    for idx, _u in ranked:                      # URL
        text = oracle.strings[idx]
        if text.startswith("http") and len(text) > 10:
            add(text)
            if sum(1 for p in picked if p.startswith("http")) >= 3:
                break
    for idx, _u in ranked:                      # 类描述符
        text = oracle.strings[idx]
        if text.startswith("L") and text.endswith(";") and "/" in text:
            add(text)
            if sum(1 for p in picked if p.startswith("L")) >= 3:
                break
    for idx, _u in ranked:                      # 普通文案（含空格）
        text = oracle.strings[idx]
        if len(text) > 8 and not text.startswith("L") and " " in text:
            add(text)
            if sum(1 for p in picked if len(p) > 8 and " " in p) >= 4:
                break
    for idx, _u in ranked:                      # 中文
        text = oracle.strings[idx]
        if any("\u4e00" <= ch <= "\u9fff" for ch in text):
            add(text)
            break
    for idx, _u in ranked:                      # 兜底补满
        if len(picked) >= minimum:
            break
        add(oracle.strings[idx])
    return picked


def check_string_refs(oracle: Oracle, dex_module, blob: bytes) -> None:
    head("C5 ★字符串引用对账（find_string_refs / apk-dex-refs）")
    needles = pick_needles(oracle)
    REP.info("C5a", f"选样 {len(needles)} 个真实字符串（androguard string_ids 共 "
                    f"{len(oracle.strings)} 条），每个都全量比对引用点集合；"
                    f"类别含 URL / 类描述符 / 普通文案 / 中文")
    total_dah = total_og = 0
    problems, sig_bad = [], []
    for needle in needles:
        got = dex_module.find_string_refs(blob, needle, limit=5000)
        if not got.get("ok"):
            problems.append((needle, "ok=False", got.get("error")))
            continue
        dah = {(r["class"], r["method"], r["insn_offset"]) for r in got["refs"]}
        og = oracle.expected_refs(needle)
        total_dah += len(dah)
        total_og += len(og)
        if got.get("truncated"):
            problems.append((needle, "truncated", "limit=5000 仍截断"))
        if dah != og:
            problems.append((needle, f"漏 {len(og - dah)} 多 {len(dah - og)}",
                             f"漏报={sorted(og - dah)[:3]} 多报={sorted(dah - og)[:3]}"))
        for r in got["refs"]:
            proto = oracle.proto_for(r["class"], r["method"], r["insn_offset"])
            if proto and proto_readable(proto) != r["signature"]:
                sig_bad.append((r["class"], r["method"], r["signature"],
                                proto_readable(proto)))
    REP.verdict(
        "C5b", not problems,
        f"{len(needles)} 个字符串的引用点集合与 androguard 完全相等"
        f"（DAH {total_dah} 点 / og {total_og} 点，逐点比对）",
        f"{len(problems)} 个字符串对不上：" + " | ".join(
            f"{n[:36]!r}: {k} {d}" for n, k, d in problems[:6]),
    )
    REP.verdict(
        "C5c", not sig_bad,
        f"refs 的 signature 字段全部等于独立推导的可读签名（{total_dah} 条）",
        f"signature 不一致 {len(sig_bad)} 处，前 5：{sig_bad[:5]}",
    )
    got = dex_module.find_string_refs(blob, "zzz-no-such-string-9f3a", limit=5000)
    REP.verdict(
        "C5d", got.get("ok") and not got.get("refs"),
        "不存在的字符串返回 ok=True + 空 refs（不瞎报）",
        f"不存在的字符串却返回 {len(got.get('refs') or [])} 条引用",
    )
    # 自洽性：扫描计数必须等于「有代码的方法数」，否则说明有方法没被扫（引用必漏）
    with_code = sum(1 for r in oracle.methods if r["code_off"])
    probe = dex_module.find_string_refs(blob, "FoliaMobile", limit=5000)
    REP.verdict(
        "C5e", probe.get("scanned_methods") == with_code and probe.get("skipped") == 0,
        f"find_string_refs 自报 scanned_methods={probe.get('scanned_methods')} = 有代码方法数 "
        f"{with_code}，skipped={probe.get('skipped')}（说明全量扫过、没跳方法）",
        f"扫描计数不实：scanned={probe.get('scanned_methods')} 应为 {with_code}，"
        f"skipped={probe.get('skipped')}",
    )


# --------------------------------------------------------------------------- #
# C6 调用点
# --------------------------------------------------------------------------- #
def check_callers(oracle: Oracle, dex_module, blob: bytes) -> None:
    head("C6 ★调用点对账（find_callers / apk-dex-callers）")
    ranked = sorted(oracle.method_calls.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    targets = [idx for idx, _u in ranked if _u][:12]
    REP.info("C6a", f"选样 {len(targets)} 个被调用次数最多的方法（有调用点的方法共 "
                    f"{len(oracle.method_calls)} 个）")

    problems, callee_bad, mnemonic_bad = [], [], []
    total_dah = total_og = 0
    for idx in targets:
        callee = oracle.callee_text(idx)
        got = dex_module.find_callers(blob, callee, limit=5000)
        if not got.get("ok"):
            problems.append((callee, "ok=False", got.get("error")))
            continue
        dah = {(r["caller_class"], r["caller_method"], r["insn_offset"])
               for r in got["callers"]}
        og = oracle.expected_callers(idx)
        total_dah += len(dah)
        total_og += len(og)
        if got.get("truncated"):
            problems.append((callee, "truncated", "limit=5000 仍截断"))
        if dah != og:
            problems.append((callee, f"漏 {len(og - dah)} 多 {len(dah - og)}",
                             f"漏报={sorted(og - dah)[:3]} 多报={sorted(dah - og)[:3]}"))
        for r in got["callers"]:
            if r["callee"] != callee:
                callee_bad.append((callee, r["callee"]))
            if not r["mnemonic"].startswith("invoke-"):
                mnemonic_bad.append((callee, r["mnemonic"]))
    REP.verdict(
        "C6b", not problems,
        f"{len(targets)} 个方法的调用点集合与 androguard 完全相等"
        f"（DAH {total_dah} 点 / og {total_og} 点，逐点比对）",
        f"{len(problems)} 个方法对不上：" + " | ".join(
            f"{n[:56]}: {k} {d}" for n, k, d in problems[:6]),
    )
    REP.verdict("C6c", not callee_bad,
                f"每条的 callee 字段都等于查询目标（{total_dah} 条）",
                f"callee 不符 {len(callee_bad)} 处：{callee_bad[:5]}")
    REP.verdict("C6d", not mnemonic_bad,
                f"每条的 mnemonic 都是 invoke-*（{total_dah} 条）",
                f"非 invoke-* {len(mnemonic_bad)} 处：{mnemonic_bad[:5]}")

    # 重载区分
    by_name: dict[str, list[int]] = defaultdict(list)
    for idx, mid in enumerate(oracle.method_ids):
        by_name[mid["name"]].append(idx)
    overload = None
    for name, idxs in by_name.items():
        if len({oracle.method_ids[i]["proto"] for i in idxs}) >= 2 \
                and sum(len(oracle.method_calls.get(i, ())) for i in idxs) >= 2:
            overload = (name, idxs)
            break
    if overload is None:
        REP.info("C6e", "找不到「同名不同签名且都有调用」的重载对，跳过重载区分检查")
    else:
        name, idxs = overload
        ok, detail = True, []
        for idx in idxs[:3]:
            callee = oracle.callee_text(idx)
            got = dex_module.find_callers(blob, callee, limit=5000)
            dah = {(r["caller_class"], r["caller_method"], r["insn_offset"])
                   for r in got.get("callers") or []}
            og = oracle.expected_callers(idx)
            if dah != og:
                ok = False
                detail.append(f"{callee}: DAH={len(dah)} og={len(og)}")
        REP.verdict("C6e", ok,
                    f"重载区分正确：{name} 的 {len(idxs)} 个签名各自只命中自己的调用点",
                    f"重载串台：{detail}")

    got = dex_module.find_callers(blob, "noSuchMethodXYZ123", limit=5000)
    REP.verdict("C6f", got.get("ok") and not got.get("callers"),
                "不存在的方法返回 ok=True + 空 callers（不瞎报）",
                f"不存在的方法却返回 {len(got.get('callers') or [])} 条")
    with_code = sum(1 for r in oracle.methods if r["code_off"])
    probe = dex_module.find_callers(blob, "toString", limit=5000)
    REP.verdict(
        "C6g", probe.get("scanned_methods") == with_code and probe.get("skipped") == 0,
        f"find_callers 自报 scanned_methods={probe.get('scanned_methods')} = 有代码方法数 "
        f"{with_code}，skipped={probe.get('skipped')}",
        f"扫描计数不实：scanned={probe.get('scanned_methods')} 应为 {with_code}，"
        f"skipped={probe.get('skipped')}",
    )


# --------------------------------------------------------------------------- #
# C7 指令摘要
# --------------------------------------------------------------------------- #
def check_insns(oracle: Oracle, dex_module, blob: bytes) -> None:
    head("C7 指令摘要对账（method_insns / apk-dex-insns）")
    with_code = [r for r in oracle.methods if r["code_off"] and not r["error"]]
    errored = [r for r in oracle.methods if r["error"]]
    REP.info("C7a", f"有代码方法 {sum(1 for r in oracle.methods if r['code_off'])} 个；"
                    f"{len(with_code)} 个能被 androguard 完整线性扫描，"
                    f"{len(errored)} 个扫描中断（InvalidInstruction）")

    bad_count, bad_size, bad_op = [], [], []
    checked = insn_total = 0
    opcodes: Counter = Counter()
    detail_rows = []

    for rec in with_code:
        got = dex_module.method_insns(blob, rec["class"], rec["name"] + rec["proto"])
        if not got.get("ok"):
            bad_count.append((rec["class"], rec["name"], "ok=False", got.get("note")))
            continue
        if got.get("code_off") != rec["code_off"]:
            bad_count.append((rec["class"], rec["name"] + rec["proto"],
                              f"选中 code_off={got.get('code_off')}",
                              f"期望 {rec['code_off']}"))
            continue
        checked += 1
        if got.get("insns_size") != rec["insns_size"]:
            bad_size.append((rec["class"], rec["name"], got.get("insns_size"),
                             rec["insns_size"]))
        if got.get("truncated"):
            bad_count.append((rec["class"], rec["name"], "truncated", ""))
        if len(got["insns"]) != len(rec["insns"]):
            bad_count.append((rec["class"], rec["name"] + rec["proto"],
                              len(got["insns"]), len(rec["insns"])))
            continue
        for a, b in zip(got["insns"], rec["insns"]):
            insn_total += 1
            opcodes[b["op"] & 0xFF] += 1
            if a["insn_offset"] != b["unit_off"] or a["opcode"] != (b["op"] & 0xFF) \
                    or a["units"] != b["units"]:
                bad_op.append((rec["class"], rec["name"], f"+{a['insn_offset']}",
                               f"DAH {a['opcode']}/{a['units']}u",
                               f"og {b['op'] & 0xFF}/{b['units']}u @+{b['unit_off']}"))
        if len(detail_rows) < 6:
            detail_rows.append((rec, got))

    REP.verdict(
        "C7b", not bad_size,
        f"{checked} 个方法全量比对 insns_size，全部一致",
        f"insns_size 不一致 {len(bad_size)} 个，前 6：{bad_size[:6]}",
    )
    REP.verdict(
        "C7c", not bad_count,
        f"{checked} 个方法的指令条数与 androguard 全量一致（合计 {insn_total} 条指令）",
        f"{len(bad_count)} 个方法指令条数/选中方法异常，前 6：{bad_count[:6]}",
    )
    REP.verdict(
        "C7d", not bad_op,
        f"逐条比对 {insn_total} 条指令的单元偏移 / opcode / 单元数，全部一致"
        f"（覆盖 {len(opcodes)} 种不同 opcode）",
        f"逐条不一致 {len(bad_op)} 处，前 6：{bad_op[:6]}",
    )

    print("  ---- 代表方法逐条对照（DAH vs androguard）----")
    for rec, got in detail_rows:
        print(f"  {rec['class']}::{rec['name']}{rec['proto']}")
        print(f"    code_off=0x{rec['code_off']:x} insns_size={rec['insns_size']} "
              f"og指令数={len(rec['insns'])} DAH指令数={len(got['insns'])}")
        pairs = list(zip(got["insns"][:5], rec["insns"][:5]))
        print("    " + " | ".join(
            f"+{a['insn_offset']}:{a['mnemonic']} vs +{b['unit_off']}:{b['name']}"
            for a, b in pairs))


# --------------------------------------------------------------------------- #
# C8 健壮性
# --------------------------------------------------------------------------- #
def check_robustness(dex_module, blob: bytes) -> None:
    head("C8 健壮性：截断/损坏 dex 必须明确异常或 ok=False")
    cases = [
        ("前 100 字节", blob[:100]),
        ("前一半", blob[: len(blob) // 2]),
        ("只有 header(0x70)", blob[:0x70]),
        ("header+1", blob[:0x71]),
        ("前 10%", blob[: len(blob) // 10]),
        ("前 95%", blob[: len(blob) * 95 // 100]),
        ("magic 损坏", b"XXXX" + blob[4:]),
        ("空字节", b""),
        ("全 0 但够长", bytes(256)),
    ]
    fns = [
        ("summarize", lambda d: dex_module.summarize(d)),
        ("Dex()", lambda d: dex_module.Dex(d)),
        ("find", lambda d: dex_module.find(d, "Folia")),
        ("methods_of", lambda d: dex_module.methods_of(d, "FoliaEngine")),
        ("find_string_refs", lambda d: dex_module.find_string_refs(d, "http")),
        ("find_callers", lambda d: dex_module.find_callers(d, "onCreate")),
        ("method_insns", lambda d: dex_module.method_insns(d, "FoliaEngine", "onCreate")),
    ]
    problems, slow, checked = [], [], 0
    for label, data in cases:
        for name, fn in fns:
            checked += 1
            t0 = time.perf_counter()
            try:
                got = fn(data)
            except dex_module.DexError:
                elapsed = time.perf_counter() - t0
                if elapsed > 2.0:
                    slow.append((label, name, round(elapsed, 2)))
                continue
            except Exception as exc:  # noqa: BLE001
                elapsed = time.perf_counter() - t0
                problems.append((label, name, type(exc).__name__,
                                 str(exc)[:70], round(elapsed, 3)))
                continue
            elapsed = time.perf_counter() - t0
            if elapsed > 2.0:
                slow.append((label, name, round(elapsed, 2)))
            if isinstance(got, dict) and got.get("ok"):
                problems.append((label, name, "ok=True", "坏输入却返回成功",
                                 round(elapsed, 3)))
    REP.verdict(
        "C8a", not problems,
        f"{len(cases)} 种坏输入 × {len(fns)} 个公开函数 = {checked} 次调用："
        "全部给出 DexError 或 ok=False，无其他异常类型泄漏、无假成功",
        f"{len(problems)} 次调用不合格，前 8：" + "; ".join(
            f"{lab}/{fn}->{kind}({msg[:40]})" for lab, fn, kind, msg, _ in problems[:8]),
    )
    REP.verdict("C8b", not slow,
                "没有一次调用超过 2 秒（无死循环迹象）",
                f"有 {len(slow)} 次超过 2 秒：{slow[:5]}")

    # 分比例截断扫描：任何比例都不许出现「ok=True 但数字漏水」
    leaks = []
    for pct in (10, 20, 25, 30, 40, 50, 60, 70, 80, 90, 95, 99):
        cut = len(blob) * pct // 100
        try:
            got = dex_module.summarize(blob[:cut])
        except dex_module.DexError:
            continue
        except Exception as exc:  # noqa: BLE001
            leaks.append((pct, type(exc).__name__, str(exc)[:50]))
            continue
        if got.get("ok"):
            leaks.append((pct, "ok=True",
                          f"classes={got.get('classes')} method_total={got.get('method_total')}"))
    REP.verdict(
        "C8c", not leaks,
        "12 个分比例截断点（10%~99%）全部被明确拒绝（DexError），没有一个报 ok=True",
        f"{len(leaks)} 个截断点被当成成功解析（数量必错）："
        + "; ".join(f"{p}%->{k}({m})" for p, k, m in leaks[:6]),
    )

    # C8d：伪造 header（把 file_size 改成截断后的长度）必须被「表越界」闸拦住
    import struct
    cut = bytearray(blob[: len(blob) // 10])
    struct.pack_into("<I", cut, 32, len(cut))          # file_size 说谎
    fake = bytes(cut)
    try:
        got = dex_module.summarize(fake)
        detail = "ok=True（伪造 header 被当成完整文件）"
        ok_d = False
    except dex_module.DexError as exc:
        detail = str(exc)
        ok_d = "越界" in detail or "截断" in detail
    except Exception as exc:  # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"
        ok_d = False
    REP.verdict("C8d", ok_d,
                f"伪造 file_size 的截断 dex 仍被拦住：{detail[:88]}",
                f"伪造 file_size 的截断 dex 没被拦住：{detail[:110]}")

    # C8e：把一条 string 的 data 偏移指到文件外 → 必须精确报错，不能给空串
    bad = bytearray(blob)
    str_off = struct.unpack_from("<I", bad, 60)[0]
    struct.pack_into("<I", bad, str_off + 4 * 5, len(blob) + 4096)
    try:
        dex_module.Dex(bytes(bad))
        detail, ok_e = "没有报错（会静默给出错误字符串 = 假结果）", False
    except dex_module.DexError as exc:
        detail, ok_e = str(exc), "超出文件长度" in str(exc)
    except Exception as exc:  # noqa: BLE001
        detail, ok_e = f"{type(exc).__name__}: {exc}", False
    REP.verdict("C8e", ok_e,
                f"单条 string 偏移越界被精确拒绝：{detail[:88]}",
                f"string 偏移越界处理不对：{detail[:110]}")

    # C8f：class_data_off 越界 → 必须记 class_data_error，而不是静默 method_count=0
    class_defs_off = struct.unpack_from("<I", blob, 100)[0]
    patched = bytearray(blob)
    struct.pack_into("<I", patched, class_defs_off + 24, len(blob) + 8192)
    patched_bytes = bytes(patched)
    instance = dex_module.Dex(patched_bytes)
    broken = [c for c in instance.class_defs() if c.get("class_data_error")]
    summary = dex_module.summarize(patched_bytes)
    ok_f = (len(broken) == 1 and summary.get("broken_class_data") == 1
            and summary.get("complete") is False)
    REP.verdict(
        "C8f", ok_f,
        f"class_data_off 越界的类被如实标记：{len(broken)} 个类带 class_data_error，"
        f"summarize 报 broken_class_data={summary.get('broken_class_data')} / "
        f"complete={summary.get('complete')}（method_total 降级为下界 {summary.get('method_total')}）",
        f"class_data 坏掉时仍在静默给数：broken={len(broken)} "
        f"broken_class_data={summary.get('broken_class_data')} "
        f"complete={summary.get('complete')}",
    )


# --------------------------------------------------------------------------- #
# C9 公开入口（解析真实文本输出）
# --------------------------------------------------------------------------- #
def _dispatch_text(sub: str, **params) -> str:
    from dah.toolgroup import dispatch
    payload = {"action": "decode",
               "params": {"sub": sub, "path": str(APK), **params},
               "budget_tokens": 1200}
    res = dispatch(payload)
    if res.get("is_error"):
        raise RuntimeError(f"dispatch {sub} 报错：{str(res.get('text'))[:200]}")
    return str(res.get("text") or "")


def _cell(regex: str, text: str, group: int = 1) -> str | None:
    m = re.search(regex, text)
    return m.group(group) if m else None


ROW_RE = re.compile(r"^· (.+?)::(.+?) @insn(\d+)", re.M)


def check_dispatch(oracle: Oracle, needle: str, callee: str, cls: str,
                   method: str, rec: dict) -> None:
    head("C9 公开入口冒烟（toolgroup.dispatch 的 apk-dex* 六个子命令，解析真实文本）")

    # apk-dex
    text = _dispatch_text("apk-dex")
    m = re.search(r"（\d+ 个 dex|：v(\d+) · (\d+) 类 · (\d+) method_id · (\d+) 字符串 · (\d+) 字节", text)
    got_cls = _cell(r"· (\d+) 类 · \d+ method_id", text)
    got_mid = _cell(r"类 · (\d+) method_id", text)
    got_str = _cell(r"method_id · (\d+) 字符串", text)
    got_sz = _cell(r"字符串 · (\d+) 字节", text)
    want = {"类": len(oracle.d.get_classes()), "method_id": len(oracle.method_ids),
            "字符串": len(oracle.strings), "字节": None}
    ok = (got_cls is not None and int(got_cls) == want["类"]
          and int(got_mid or -1) == want["method_id"]
          and int(got_str or -1) == want["字符串"])
    REP.verdict(
        "C9a", ok,
        f"apk-dex 文本报 类 {got_cls} / method_id {got_mid} / 字符串 {got_str} / "
        f"字节 {got_sz}，前 3 项与 androguard 相等",
        f"apk-dex 文本计数与 androguard 不等：类 {got_cls} vs {want['类']}、"
        f"method_id {got_mid} vs {want['method_id']}、字符串 {got_str} vs {want['字符串']}",
    )

    # apk-dex-methods
    text = _dispatch_text("apk-dex-methods", **{"class": cls})
    got_m = _cell(r"：(\d+) 个方法、(\d+) 个字段", text)
    got_f = _cell(r"个方法、(\d+) 个字段", text)
    og_m = sum(1 for r in oracle.methods if r["class"] == rec["class"])
    og_f = next((len(c["fields"]) for c in oracle.classes if c["class"] == rec["class"]), -1)
    REP.verdict(
        "C9b", got_m is not None and int(got_m) == og_m and int(got_f or -1) == og_f,
        f"apk-dex-methods {cls}: {got_m} 个方法 / {got_f} 个字段，与 androguard "
        f"({og_m}/{og_f}) 相等",
        f"apk-dex-methods {cls}: 文本 {got_m}/{got_f} vs og {og_m}/{og_f}",
    )

    # apk-dex-refs
    text = _dispatch_text("apk-dex-refs", query=needle)
    og = oracle.expected_refs(needle)
    got_n = _cell(r"结论：≥?(\d+) 条引用", text)
    rows = {(c, mm, int(off)) for c, mm, off in ROW_RE.findall(text)}
    outside = rows - og
    REP.verdict(
        "C9c", got_n is not None and int(got_n) == len(og) and not outside and rows,
        f"apk-dex-refs {needle[:28]!r}: 结论 {got_n} 条 == androguard {len(og)} 条；"
        f"文本里 {len(rows)} 个引用点全部命中真值",
        f"apk-dex-refs {needle[:28]!r}: 结论 {got_n} vs og {len(og)}；真值外 "
        f"{sorted(outside)[:3]}；行数 {len(rows)}",
    )

    # apk-dex-callers
    text = _dispatch_text("apk-dex-callers", symbol=callee)
    idxs = [i for i, _mi in enumerate(oracle.method_ids)
            if oracle.callee_text(i) == callee]
    og = oracle.expected_callers(idxs[0]) if idxs else set()
    got_n = _cell(r"结论：≥?(\d+) 条调用点", text)
    rows = {(c, mm, int(off)) for c, mm, off in ROW_RE.findall(text)}
    outside = rows - og
    # 切分口径（已修 toolgroup）：默认 limit=8 时结论必须是「≥8 条…（已截断…）」，
    # 不能把「前 8 条」说成总数；展示出的每一行必须都是真值内的调用点。
    truncated_ok = (
        got_n is not None
        and (int(got_n) == len(og) or "截断" in text or text.count("≥") > 0)
    )
    REP.verdict(
        "C9d", truncated_ok and not outside and bool(rows),
        f"apk-dex-callers {callee[:44]}: 默认结论 {got_n} 条（真值 {len(og)}，"
        f"{'已声明截断' if '截断' in text else '未截断'}）；"
        f"展示 {len(rows)} 行全部命中真值",
        f"apk-dex-callers {callee[:44]}: 结论 {got_n} vs og {len(og)}；真值外 "
        f"{sorted(outside)[:3]}；行数 {len(rows)}；截断提示={'有' if '截断' in text else '无'}",
    )
    # 归因：把 limit 提到上限 40，若等于真值则证明 xref 本身没漏，纯粹被 limit 截断
    text40 = _dispatch_text("apk-dex-callers", symbol=callee, limit=40)
    got_n40 = _cell(r"结论：≥?(\d+) 条调用点", text40)
    REP.verdict(
        "C9d2", got_n40 is not None and int(got_n40) == len(og),
        f"同一查询用 limit=40：结论 {got_n40} 条 == androguard {len(og)} 条 "
        "→ 默认值下的差距完全来自 toolgroup 的 limit 截断，find_callers 本身不漏报",
        f"limit=40 仍不等：{got_n40} vs {len(og)}（说明 find_callers 真有漏报）",
    )

    # apk-dex-insns
    text = _dispatch_text("apk-dex-insns", **{"class": cls, "method": method})
    got_n = _cell(r"结论：≥?(\d+) 条指令", text)
    got_code = _cell(r"code_off=0x([0-9a-fA-F]+)", text)
    got_units = _cell(r"code_off=0x[0-9a-fA-F]+ (\d+) units", text)
    og_by_off = {ins["unit_off"]: ins for ins in rec["insns"]}
    row_re = re.compile(r"^· \+(\d+) (\S+)(?: (.*))?$", re.M)
    rows = row_re.findall(text)
    bad_rows = []
    for off_txt, name, _target in rows:
        ref = og_by_off.get(int(off_txt))
        if ref is None or ref["name"] != name:
            bad_rows.append((off_txt, name, ref["name"] if ref else None))
    ok = (got_n is not None
          and (int(got_n) == len(rec["insns"]) or "截断" in text or "≥" in text)
          and got_code is not None and int(got_code, 16) == rec["code_off"]
          and got_units is not None and int(got_units) == rec["insns_size"]
          and not bad_rows)
    # 精确计数另跑一次大 limit，避免只靠"声明截断"就算过
    text_big = _dispatch_text("apk-dex-insns", limit=200, **{"class": cls, "method": method})
    got_n_big = _cell(r"结论：≥?(\d+) 条指令", text_big)
    REP.verdict(
        "C9e", ok and got_n_big is not None and int(got_n_big) == len(rec["insns"]),
        f"apk-dex-insns {cls}::{method}: 默认结论 {got_n} / limit=200 结论 {got_n_big} "
        f"== og {len(rec['insns'])} 条；code_off=0x{got_code} / {got_units} units 均与 og 相等；"
        f"展示的 {len(rows)} 条助记符逐条命中",
        f"apk-dex-insns 不一致：结论 {got_n}/{got_n_big} vs {len(rec['insns'])}；"
        f"code_off={got_code} vs {rec['code_off']:x}；units={got_units} vs "
        f"{rec['insns_size']}；助记符错 {bad_rows[:5]}",
    )

    # apk-dex-find
    text = _dispatch_text("apk-dex-find", query="Folia")
    got_n = _cell(r"命中 (\d+) 个类", text)
    expected = oracle.find_expected_classes("Folia")
    REP.verdict(
        "C9f", got_n is not None and int(got_n) == len(expected),
        f"apk-dex-find Folia: 命中 {got_n} 个类 == 独立复刻的判定逻辑 {len(expected)} 个",
        f"apk-dex-find Folia: 文本 {got_n} vs 独立复刻 {len(expected)}"
        "（根因同 C9d：toolgroup._act_apk 把 limit 默认 8 传给 dex_find，"
        "ops 又用截断后的 len(hits) 当命中数）",
    )
    text40 = _dispatch_text("apk-dex-find", query="Folia", limit=40)
    got_n40 = _cell(r"命中 (\d+) 个类", text40)
    REP.verdict(
        "C9f2", got_n40 is not None and int(got_n40) == len(expected),
        f"同一查询用 limit=40：命中 {got_n40} 个类 == 独立复刻 {len(expected)} 个 "
        "→ 类匹配逻辑本身正确，默认值下只是被 limit 截断",
        f"limit=40 仍不等：{got_n40} vs {len(expected)}（说明 find 真有漏报/多报）",
    )
    REP.info("C9g", "公开入口的 apk-dex-refs/callers/insns 只把明细放在渲染文本里"
                    "（log JSON 的 data 为空），本组检查因此解析文本；详见报告「越界问题」")


# --------------------------------------------------------------------------- #
# 覆盖度统计（让「没找到问题」这件事有分量）
# --------------------------------------------------------------------------- #
def print_coverage(oracle: Oracle) -> None:
    head("覆盖度统计（这次到底比对了多少东西）")
    ops: Counter = Counter()
    ref_kinds: Counter = Counter()
    units_total = 0
    for rec in oracle.methods:
        if rec["error"] or not rec["insns"]:
            continue
        for ins in rec["insns"]:
            op = ins["op"] & 0xFF
            ops[op] += 1
            units_total += ins["units"]
            if op in CONST_STRING_OPS:
                ref_kinds["const-string"] += 1
            elif op in INVOKE_METHOD_OPS:
                ref_kinds["invoke-*"] += 1
            elif 0x52 <= op <= 0x6D:
                ref_kinds["field(iget/iput/sget/sput)"] += 1
            elif op in (0x1C, 0x1F, 0x20, 0x22, 0x23, 0x24, 0x25):
                ref_kinds["type"] += 1
            elif op == 0x00 and ins["name"].endswith("-payload"):
                ref_kinds["payload"] += 1

    REP.info("COV1", f"类 {len(oracle.classes)} / 已编码方法 {len(oracle.methods)} "
                     f"（有代码 {sum(1 for r in oracle.methods if r['code_off'])}） / "
                     f"method_ids {len(oracle.method_ids)} / field_ids {len(oracle.fields)} / "
                     f"strings {len(oracle.strings)} / types {oracle.header.type_ids_size}")
    REP.info("COV2", f"逐条比对指令 {sum(ops.values())} 条，覆盖 {len(ops)} 种 opcode，"
                     f"合计 {units_total} 个 16 位单元")
    REP.info("COV3", "常量池引用指令分布：" + "、".join(
        f"{k} {v} 条" for k, v in sorted(ref_kinds.items(), key=lambda kv: -kv[1])))
    top = "、".join(f"0x{op:02x}/{oracle_name(oracle, op)}×{n}"
                    for op, n in ops.most_common(10))
    REP.info("COV4", f"最高频 opcode：{top}")
    jumbo = ops.get(0x1B, 0)
    REP.info("COV5", f"const-string/jumbo(0x1B) 出现 {jumbo} 次"
                     + ("（本样本没走到 jumbo 分支，该分支只由单测的合成 dex 覆盖）"
                        if jumbo == 0 else "（jumbo 分支已被真实样本覆盖）"))
    used_strings = sum(1 for idx in range(len(oracle.strings))
                       if oracle.string_uses.get(idx))
    invoked = sum(1 for idx in range(len(oracle.method_ids))
                  if oracle.method_calls.get(idx))
    REP.info("COV6", f"被引用的字符串 {used_strings}/{len(oracle.strings)} 条；"
                     f"被调用的 method_id {invoked}/{len(oracle.method_ids)} 个")
    REP.info("COV7", "未覆盖项：本样本只有 1 个 dex（多 dex 合并路径未验证）；"
                     "invoke-polymorphic(45cc)/invoke-custom(35c)/const-method-handle 若计数为 0 则未验证；"
                     "compact dex / odex 明确不支持（不在本次修复范围）")


def oracle_name(oracle: Oracle, opcode: int) -> str:
    for rec in oracle.methods:
        for ins in rec["insns"]:
            if (ins["op"] & 0xFF) == opcode:
                return ins["name"]
    return "?"


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    if not APK.exists():
        print(f"[FAIL] 素材不存在：{APK}")
        return 1
    blob = load_blob()
    print(f"素材：{APK}")
    print(f"  {DEX_ENTRY}: {len(blob)} 字节, magic={blob[:8]!r}")

    silence_androguard()

    import androguard
    import dah.apk.dex as dex_module
    print(f"  androguard {androguard.__version__}；DAH 被测模块 {dex_module.__file__}")

    dah_dex = dex_module.Dex(blob)
    dah_classes = dah_dex.class_defs()
    oracle = Oracle(blob)
    print(f"  androguard 真值：{len(oracle.classes)} 类 / {len(oracle.methods)} 个已编码方法 / "
          f"{len(oracle.strings)} 字符串 / {len(oracle.method_ids)} method_id / "
          f"{len(oracle.fields)} field_id")
    total_insns = sum(len(r["insns"]) for r in oracle.methods)
    print(f"  androguard 线性扫描：{sum(1 for r in oracle.methods if r['code_off'])} 个有代码方法，"
          f"共 {total_insns} 条指令")

    check_header(oracle, dex_module, blob)
    check_class_list(oracle, dah_classes, dah_dex)
    check_member_counts(oracle, dah_classes)
    check_code_off(oracle, dah_classes)
    check_string_refs(oracle, dex_module, blob)
    check_callers(oracle, dex_module, blob)
    check_insns(oracle, dex_module, blob)
    check_robustness(dex_module, blob)
    print_coverage(oracle)

    # 公开入口：挑引用点不多不少（2~20）的字符串 + 调用点 2~20 的方法
    ranked_str = sorted(oracle.string_uses.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    needle = next(oracle.strings[i] for i, u in ranked_str if 2 <= len(
        oracle.expected_refs(oracle.strings[i])) <= 20)
    ranked_call = sorted(oracle.method_calls.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    callee_idx = next(i for i, u in ranked_call if 2 <= len(u) <= 20)
    callee = oracle.callee_text(callee_idx)
    caller_java, caller_name, _off = sorted(oracle.method_calls[callee_idx])[0]
    caller_desc = java_to_desc(caller_java)
    rec = next(r for r in oracle.methods
               if r["class"] == caller_desc and r["name"] == caller_name and r["insns"])
    check_dispatch(oracle, needle, callee, caller_desc, caller_name, rec)

    head("汇总")
    print(f"PASS {REP.n_pass} / FAIL {REP.n_fail} / INFO {REP.n_info}")
    if REP.fails:
        print("FAIL 明细：")
        for line in REP.fails:
            print("  - " + line)
    return 1 if REP.n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
