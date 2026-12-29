#!/usr/bin/env python
"""bench_apk_roundtrip —— 用 Google 官方 apksig 仲裁 DAH「改包 → 重新签名」流水线。

为什么要有这个脚本
------------------
DAH 的 APK 签名是自己实现的（`dah/apk/sign.py`：v1 JAR + v2 APK Signature Scheme），
而它自带的 `verify()` 用同一套摘要算法 —— 这是**闭环自证**：两边一起错也能互相通过。
唯一的破局办法是外部仲裁器：`data/tools/apksig/` 里的 Google 官方 **apksig 8.6.0**
（apksigner 的引擎）+ 一个已编译的 `VerifyApk`。

本脚本按顺序验 5 件事（每条独立判定）：

1. 基准完好性  —— DAH 默认流水线（v1+v2）签出的基准包，官方验证器必须接受；
2. 改包未重签  —— 换掉一个条目但保留旧签名，官方验证器必须**拒绝**。
                  这条是第 3 条的前提：若官方验证器连篡改都发现不了，第 3 条的「通过」毫无意义；
3. 改包 + 重签 —— 第 2 条产物用 DAH 调试密钥重签，官方验证器必须**接受**（核心用例）；
4. DAH 复核    —— 对第 3 条产物调 `dah.apk.sign.verify()`，与 apksig 结论并列打印。
                  **只观察**，DAH 说什么都不算失败（DAH 的 v2 实现正在修）；
5. shipped 路径 —— 走 `dah.toolgroup.dispatch` 的 `decode/apk-sign` 与 `decode/apk-verify`，
                  确认模型真实使用的对外入口能跑通（库级调用不算数）。

读仲裁器输出必须知道的两件事
----------------------------
1. **`errors=0` 不等于「没有错误」**。`VerifyApk` 打印的是 `Result.getErrors()`，而该方法只返回
   **顶层** `mErrors`，不聚合每个签名者子结果里的错误。实测 DAH 的 v2 产物：顶层 `errors=0`、
   签名者级却有一条 `Malformed APK Signature Scheme v2 signature record #1`，最终 `verified=false`。
   所以本脚本一律把 **`verified` 当权威信号**，`errors` 只作为加强条件记录。
2. **apksig 会真的解析二进制 AndroidManifest.xml**。`ApkVerifier.verify()` 在没有显式
   `setMinCheckedPlatformVersion` 时，从清单里读 `minSdkVersion`（`ApkUtils.
   getMinSdkVersionFromBinaryAndroidManifest`）再决定要验哪些方案：
     * minSdk < 24 → JAR(v1) 签名**必须**验；minSdk < 28 → v2 **必须**验；
     * `targetSandboxVersion > 1` 却没有 v2+ → 直接报错；
     * **minSdk < 18** 时 v1 只按清单里的 `Digest-Algorithms`（缺省 `"SHA SHA1"`）找摘要，
       只写 `SHA-256-Digest` 的清单会被判「没有可用摘要」。
   所以基准包必须带**可解析的 AXML**（`build_manifest()` 手写），随便塞几个字节的假 manifest
   会让 apksig 抛 `ApkFormatException`，而不是给出 `verified=false`。

基准包的口径
------------
`minSdkVersion=21 / targetSdkVersion=24`：

* 21 ≥ 18 让 DAH 的 SHA-256 清单可用，且 < 24 让 v1 必须验、< 28 让 v2 必须验；
* targetSdk 24 < 30 —— 这样「只签 v1」的包在官方看来是**完全合法**的。失败归因时
  （`_attribution_line`）才能干净地区分「v1 坏了」和「v2 坏了」，而不是被
  `MIN_SIG_SCHEME_FOR_TARGET_SDK_NOT_MET` 搅在一起。

用法
----
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_apk_roundtrip.py
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_apk_roundtrip.py --keep

退出码：有 FAIL → 1，全 PASS → 0。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dah import toolgroup  # noqa: E402
from dah.apk import axml  # noqa: E402
from dah.apk import ops as apk_ops  # noqa: E402
from dah.apk import sign as apk_sign  # noqa: E402
from dah.apk import zip as apk_zip  # noqa: E402

#: 官方仲裁器（已就绪，不需要编译）
APKSIG_DIR = REPO_ROOT / "data" / "tools" / "apksig"
APKSIG_JAR = APKSIG_DIR / "apksig-8.6.0.jar"
APKSIG_KOTLIN = APKSIG_DIR / "kotlin-stdlib.jar"

#: 临时产物根目录（构造的基准包、改包产物、重签产物都落在这里）
TMP_ROOT = REPO_ROOT / "data" / "tmp" / "bench_apk_roundtrip"

#: 改包用的条目名与内容：**故意等长**（22 → 22）。这样「改包未重签」被判失败时，
#: 原因只能是内容摘要对不上，而不可能是长度变化引起的布局错位。
PAYLOAD_ENTRY = "assets/payload.bin"
PAYLOAD_ORIGINAL = b"DAH-ROUNDTRIP-ORIGINAL"
PAYLOAD_TAMPERED = b"DAH-ROUNDTRIP-TAMPERED"

#: 基准包 SDK 口径（为什么不取 33 见模块 docstring「基准包的口径」）
FIXTURE_MIN_SDK = 21
FIXTURE_TARGET_SDK = 24

DEBUG_KEY_CN = "DAH Roundtrip Bench"


# ---------------------------------------------------------------------------
# 最小 AXML 二进制清单（手写；为什么必须真的可解析见模块 docstring）
# ---------------------------------------------------------------------------
AXML_TYPE_XML = 0x0003
AXML_TYPE_STRING_POOL = 0x0001
AXML_TYPE_RESOURCE_MAP = 0x0180
AXML_TYPE_START_NAMESPACE = 0x0100
AXML_TYPE_END_NAMESPACE = 0x0101
AXML_TYPE_START_ELEMENT = 0x0102
AXML_TYPE_END_ELEMENT = 0x0103
AXML_TYPE_INT_DEC = 0x10
AXML_NO_ENTRY = 0xFFFFFFFF
ANDROID_NS = "http://schemas.android.com/apk/res/android"
#: 系统属性的资源 id（apksig 靠这两个常量认 minSdkVersion / targetSdkVersion，只认 res id 不认名字）
ATTR_MIN_SDK = 0x0101020C
ATTR_TARGET_SDK = 0x01010270


def _utf8_len(value: int) -> bytes:
    """AXML 变长长度前缀（1 或 2 字节，高位置位表示两字节）。"""
    if value > 0x7F:
        return bytes(((value >> 8) | 0x80, value & 0xFF))
    return bytes((value,))


def _string_pool(strings: Sequence[str]) -> bytes:
    """UTF-8 字符串池（只用 ASCII / BMP 字符串，UTF-16 长度即字符数）。"""
    data = bytearray()
    offsets: list[int] = []
    for text in strings:
        encoded = text.encode("utf-8")
        offsets.append(len(data))
        data += _utf8_len(len(text))        # UTF-16 长度（字符数）
        data += _utf8_len(len(encoded))     # UTF-8 字节长度
        data += encoded + b"\x00"
    data += b"\x00" * ((-len(data)) % 4)
    header_size = 0x1C
    strings_start = header_size + 4 * len(strings)
    size = strings_start + len(data)
    header = struct.pack("<HHI", AXML_TYPE_STRING_POOL, header_size, size)
    header += struct.pack("<IIIII", len(strings), 0, 0x00000100, strings_start, 0)
    return header + b"".join(struct.pack("<I", off) for off in offsets) + bytes(data)


def _resource_map(ids: Sequence[int]) -> bytes:
    """资源映射表：第 i 项就是字符串池第 i 个串的属性资源 id。"""
    return (
        struct.pack("<HHI", AXML_TYPE_RESOURCE_MAP, 8, 8 + 4 * len(ids))
        + b"".join(struct.pack("<I", value) for value in ids)
    )


def _namespace(kind: int, prefix_index: int, uri_index: int) -> bytes:
    return struct.pack(
        "<HHIIIII", kind, 16, 24, 1, AXML_NO_ENTRY, prefix_index, uri_index,
    )


def _start_element(name_index: int, attributes: Sequence[tuple[int, int, int]]) -> bytes:
    """attributes 每项是 (命名空间串索引, 属性名串索引, 整型值)。"""
    ext = struct.pack("<II", AXML_NO_ENTRY, name_index)
    ext += struct.pack("<HHHHHH", 0x14, 0x14, len(attributes), 0, 0, 0)
    for ns_index, attr_name_index, value in attributes:
        ext += struct.pack("<III", ns_index, attr_name_index, AXML_NO_ENTRY)
        ext += struct.pack("<HBBI", 8, 0, AXML_TYPE_INT_DEC, value)
    return (
        struct.pack("<HHII", AXML_TYPE_START_ELEMENT, 16, 16 + len(ext), 1)
        + struct.pack("<I", AXML_NO_ENTRY)
        + ext
    )


def _end_element(name_index: int) -> bytes:
    return struct.pack(
        "<HHIIIII", AXML_TYPE_END_ELEMENT, 16, 24, 1,
        AXML_NO_ENTRY, AXML_NO_ENTRY, name_index,
    )


def build_manifest(
    *, min_sdk: int = FIXTURE_MIN_SDK, target_sdk: int = FIXTURE_TARGET_SDK,
) -> bytes:
    """生成 `<manifest><uses-sdk android:minSdkVersion=... android:targetSdkVersion=.../>` 的 AXML。"""
    # 字符串池：属性名必须排最前（资源映射表按字符串索引对齐）
    strings = ["minSdkVersion", "targetSdkVersion", "manifest", "uses-sdk", "android", ANDROID_NS]
    chunks = [
        _string_pool(strings),
        _resource_map([ATTR_MIN_SDK, ATTR_TARGET_SDK]),
        _namespace(AXML_TYPE_START_NAMESPACE, 4, 5),
        _start_element(2, []),                                          # <manifest>
        _start_element(3, [(5, 0, min_sdk), (5, 1, target_sdk)]),       #   <uses-sdk .../>
        _end_element(3),
        _end_element(2),
        _namespace(AXML_TYPE_END_NAMESPACE, 4, 5),
    ]
    body = b"".join(chunks)
    return struct.pack("<HHI", AXML_TYPE_XML, 8, 8 + len(body)) + body


# ---------------------------------------------------------------------------
# 最小 APK（构造基准包）
# ---------------------------------------------------------------------------
def build_fixture_apk(target: Path) -> dict[str, Any]:
    """构造一个最小但**结构严谨**的 APK：真 AXML 清单 + dex + arsc + 一个可改的条目。"""
    manifest = build_manifest()
    entries = {
        "AndroidManifest.xml": manifest,
        "classes.dex": b"dex\n035\x00" + b"\x00" * 112,
        "resources.arsc": b"\x02\x00\x0c\x00" + b"\x00" * 60,
        PAYLOAD_ENTRY: PAYLOAD_ORIGINAL,
        "res/raw/note.txt": b"DAH apk roundtrip bench fixture\n",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 0
            archive.writestr(info, payload)
    raw = target.read_bytes()
    return {
        "path": target,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "entries": sorted(entries),
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# 官方仲裁器
# ---------------------------------------------------------------------------
class OracleError(RuntimeError):
    """apksig 没能给出可解析的结果（java 缺失 / 包结构坏到抛异常）。"""


def java_executable() -> str:
    found = shutil.which("java")
    if not found:
        raise OracleError("PATH 里找不到 java（apksig 是 JVM 库，没有 java 无法仲裁）")
    return found


def apksig_command(apk: Path) -> list[str]:
    classpath = os.pathsep.join([str(APKSIG_JAR), str(APKSIG_KOTLIN), str(APKSIG_DIR)])
    return [java_executable(), "-cp", classpath, "VerifyApk", str(apk)]


def run_apksig(apk: Path, *, timeout: int = 180) -> dict[str, Any]:
    """跑官方验证器并解析输出（VerifyApk 的输出全是 ASCII）。"""
    command = apksig_command(apk)
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise OracleError(f"apksig 超时（>{timeout}s）：{apk.name}") from exc
    parsed: dict[str, Any] = {
        "argv": " ".join(command),
        "returncode": proc.returncode,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
        "signers": [],
        "error_lines": [],
        "warning_lines": [],
        "verified": None,
        "v1": None,
        "v2": None,
        "v3": None,
        "errors": None,
        "warnings": None,
    }
    for raw_line in parsed["stdout"].splitlines():
        line = raw_line.strip()
        if line.startswith("verified="):
            parsed["verified"] = line.split("=", 1)[1].strip().lower() == "true"
        elif line.startswith("v1="):
            parsed["v1"] = line.split("=", 1)[1].strip().lower() == "true"
        elif line.startswith("v2="):
            parsed["v2"] = line.split("=", 1)[1].strip().lower() == "true"
        elif line.startswith("v3="):
            parsed["v3"] = line.split("=", 1)[1].strip().lower() == "true"
        elif line.startswith("signer="):
            parsed["signers"].append(line.split("=", 1)[1].strip())
        elif line.startswith("errors="):
            parsed["errors"] = _as_int(line.split("=", 1)[1])
        elif line.startswith("warnings="):
            parsed["warnings"] = _as_int(line.split("=", 1)[1])
        elif line.startswith("[E]"):
            parsed["error_lines"].append(line)
        elif line.startswith("[W]"):
            parsed["warning_lines"].append(line)
    if parsed["verified"] is None:
        raise OracleError(
            "apksig 没有输出 verified= 行（说明验证器抛异常了，不是判定失败）\n"
            + format_oracle_output(parsed)
        )
    return parsed


def _as_int(text: str) -> int | None:
    try:
        return int(text.strip())
    except (TypeError, ValueError):
        return None


def format_oracle_output(parsed: dict[str, Any], *, limit: int = 2400) -> str:
    """把 apksig 的调用与输出压成可粘贴片段（FAIL 时要原样报出来）。"""
    lines = [f"  $ {parsed.get('argv', '')}", f"  exit={parsed.get('returncode')}"]
    stdout = (parsed.get("stdout") or "").strip()
    stderr = (parsed.get("stderr") or "").strip()
    if stdout:
        lines.append("  --- stdout ---")
        lines.extend("  " + line for line in stdout.splitlines()[:24])
    if stderr:
        lines.append("  --- stderr ---")
        lines.extend("  " + line for line in stderr.splitlines()[:16])
    return "\n".join(lines)[:limit]


def oracle_summary(parsed: dict[str, Any]) -> str:
    return (
        f"verified={parsed['verified']} errors={parsed['errors']} "
        f"v1={parsed['v1']} v2={parsed['v2']} v3={parsed['v3']}"
        + (f" warnings={parsed['warnings']}" if parsed.get("warnings") else "")
    )


# ---------------------------------------------------------------------------
# 用例记录
# ---------------------------------------------------------------------------
class Bench:
    """按行累积 [PASS]/[FAIL]，另记 [INFO]（INFO 不进 total/pass/fail）。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(self, number: int, name: str, ok: bool, detail: str, extra: str = "") -> bool:
        status = "PASS" if ok else "FAIL"
        self.rows.append({"number": number, "name": name, "status": status, "detail": detail})
        print(f"[{status}] 用例{number} {name:<14} {detail}")
        if extra:
            print(extra)
        return ok

    def info(self, detail: str) -> None:
        self.rows.append({"number": 0, "name": "", "status": "INFO", "detail": detail})
        print(f"[INFO] {detail}")

    @property
    def total(self) -> int:
        return sum(1 for row in self.rows if row["status"] in ("PASS", "FAIL"))

    @property
    def passed(self) -> int:
        return sum(1 for row in self.rows if row["status"] == "PASS")

    @property
    def failed(self) -> int:
        return sum(1 for row in self.rows if row["status"] == "FAIL")

    @property
    def infos(self) -> int:
        return sum(1 for row in self.rows if row["status"] == "INFO")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _decode_manifest_probe(manifest: bytes) -> str:
    """用 DAH 自己的 AXML 解码器做一次构造自检（最终仍由 apksig 裁决）。"""
    try:
        text = axml.decode(manifest)
    except Exception as exc:  # noqa: BLE001 - 自检失败不该中断验收
        return f"解码失败（{type(exc).__name__}: {exc}）"
    return " ".join(text.split())


def _has_v1_signature(apk_path: Path) -> bool:
    """产物里是否还留着 v1 签名三件套（用来证明「改包但没重签」）。"""
    try:
        with zipfile.ZipFile(apk_path) as archive:
            names = {name.upper() for name in archive.namelist()}
    except (OSError, zipfile.BadZipFile):
        return False
    has_block = any(
        name.startswith("META-INF/") and name.endswith((".RSA", ".DSA", ".EC"))
        for name in names
    )
    return has_block and "META-INF/MANIFEST.MF" in names


def _dispatch_ok(text: str) -> bool:
    """dispatch 的单块文本首行形如 `DAH[decode] ok 0.0s budget=900`。"""
    first = (text.splitlines() or [""])[0]
    return " ok " in f" {first} "


def _has_verify_evidence(text: str) -> bool:
    """apk-verify 分支独有的证据行，说明接线真的走到了校验逻辑（而不是参数报错早退）。"""
    return ("v1：" in text) or ("v2：" in text) or ("未签名" in text) or ("无签名块" in text)


def _dispatch_excerpt(sub: str, text: str) -> str:
    lines = [f"  --- dispatch decode/{sub} ---"]
    lines.extend("  " + line for line in (text.splitlines() or [])[:14])
    return "\n".join(lines)


def attribution_line(source_apk: Path, key: Any, workdir: Path) -> str:
    """失败归因：同一份输入分别「只签 v1」「只签 v2」，看是哪条方案不被官方接受。

    只作为 [INFO] 证据输出 —— 它不改变任何用例的判定，但能把「fixture 不合法」「v1 坏了」
    「v2 坏了」区分开，否则 FAIL 行的 verified=False 是没有信息量的。
    """
    parts: list[str] = []
    for label, kwargs in (
        ("v1only", {"v1": True, "v2": False}),
        ("v2only", {"v1": False, "v2": True}),
    ):
        target = workdir / f"attr-{label}.apk"
        try:
            apk_sign.sign_apk(source_apk, target, key, align=True, **kwargs)
            result = run_apksig(target)
            parts.append(
                f"{label} → verified={result['verified']} errors={result['errors']} "
                f"v1={result['v1']} v2={result['v2']} err_lines={result['error_lines']}"
            )
        except (apk_sign.SignError, apk_zip.ApkError, OracleError) as exc:
            parts.append(f"{label} → 无法完成（{type(exc).__name__}: {exc}）")
    return "归因（同包分开签）：" + " ｜ ".join(parts)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def preflight() -> list[str]:
    """仲裁器与依赖自检；返回人读的环境描述。"""
    if not APKSIG_JAR.is_file():
        raise OracleError(f"缺 apksig jar：{APKSIG_JAR}")
    if not APKSIG_KOTLIN.is_file():
        raise OracleError(f"缺 kotlin-stdlib：{APKSIG_KOTLIN}")
    verify_class = APKSIG_DIR / "VerifyApk.class"
    if not verify_class.is_file():
        raise OracleError(f"缺 VerifyApk.class：{verify_class}（应是已编译好的仲裁器入口）")
    notes = [f"java={java_executable()}"]
    if not apk_sign.has_cryptography():
        raise OracleError(
            "缺 cryptography（DAH 的签名实现依赖它）："
            "pip install cryptography -i https://pypi.tuna.tsinghua.edu.cn/simple"
        )
    notes.append(f"cryptography=ok apksig={APKSIG_JAR.name}")
    return notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="用 Google 官方 apksig 仲裁 DAH 的「改包 → 重新签名」流水线",
    )
    parser.add_argument("--keep", action="store_true", help="保留临时产物（默认跑完清理）")
    args = parser.parse_args(argv)

    bench = Bench()
    started = time.perf_counter()
    workdir = TMP_ROOT / time.strftime("%Y%m%d-%H%M%S")
    workdir.mkdir(parents=True, exist_ok=True)
    signed_path: Path | None = None

    print("=" * 96)
    print("DAH APK 改包/重签 端到端验收 —— 仲裁器：Google 官方 apksig 8.6.0（apksigner 同款引擎）")
    print("=" * 96)
    try:
        try:
            bench.info("环境 " + " · ".join(preflight()))
        except OracleError as exc:
            bench.record(0, "环境 preflight", False, str(exc))
            return _finish(bench, workdir, args, started, signed_path)

        # ---- 构造基准包 ------------------------------------------------------
        unsigned = workdir / "00-fixture-unsigned.apk"
        fixture = build_fixture_apk(unsigned)
        bench.info(
            f"基准 APK 构造：{unsigned.name} bytes={fixture['bytes']} "
            f"sha256={fixture['sha256'][:16]}… 条目={','.join(fixture['entries'])}"
        )
        bench.info(
            f"清单 minSdkVersion={FIXTURE_MIN_SDK} targetSdkVersion={FIXTURE_TARGET_SDK}"
            f"（手写 AXML {len(fixture['manifest'])} 字节，DAH 解码自检：{_decode_manifest_probe(fixture['manifest'])}）"
        )
        unsigned_oracle = run_apksig(unsigned)
        bench.info(f"未签名对照（证明仲裁器不是「永远通过」）apksig {oracle_summary(unsigned_oracle)}")

        key = apk_sign.generate_key(2048, common_name=DEBUG_KEY_CN)

        # ---- 用例 1：基准完好性（DAH 默认流水线 v1+v2） -----------------------
        baseline = workdir / "01-baseline-signed.apk"
        baseline_ready = False
        try:
            sign_info = apk_sign.sign_apk(unsigned, baseline, key, v1=True, v2=True, align=True)
            baseline_oracle = run_apksig(baseline)
            baseline_ready = True
            case1_ok = bool(baseline_oracle["verified"]) and (baseline_oracle["errors"] or 0) == 0
            detail = f"apksig {oracle_summary(baseline_oracle)} DAH产物={sign_info['bytes']}B"
            if not case1_ok:
                detail += "  ← 官方不接受 DAH 默认(v1+v2)签出的包"
            bench.record(
                1, "基准完好性", case1_ok, detail,
                "" if case1_ok else format_oracle_output(baseline_oracle),
            )
            if not case1_ok:
                bench.info("注：VerifyApk 的 errors 只统计顶层错误，签名者级错误不会出现在 stdout 里，"
                           "应以 verified 为准")
                bench.info(attribution_line(unsigned, key, workdir))
        except (apk_sign.SignError, apk_zip.ApkError, OracleError) as exc:
            bench.record(1, "基准完好性", False, f"异常：{type(exc).__name__}: {exc}")

        # ---- 用例 2：改包但**不**重签，官方必须判失败 -------------------------
        tampered = workdir / "02-tampered-unsigned.apk"
        tampered_ready = False
        if not baseline_ready:
            bench.record(2, "改包未重签", False, "基准包不可用（用例1 没产出可用产物）")
        else:
            try:
                change = apk_ops.replace_files(
                    baseline, tampered, {PAYLOAD_ENTRY: PAYLOAD_TAMPERED},
                    strip_sig=False, align=True,
                )
                if not change.get("ok"):
                    bench.record(2, "改包未重签", False, f"DAH 改包失败：{change.get('summary')}")
                else:
                    tampered_oracle = run_apksig(tampered)
                    changed_bytes = apk_zip.read_entry(tampered, PAYLOAD_ENTRY)
                    kept_old_signature = _has_v1_signature(tampered)
                    content_ok = changed_bytes == PAYLOAD_TAMPERED
                    tampered_ready = content_ok
                    case2_ok = (
                        tampered_oracle["verified"] is False and content_ok and kept_old_signature
                    )
                    detail = (
                        f"apksig {oracle_summary(tampered_oracle)} "
                        f"条目已改={content_ok} 旧签名保留={kept_old_signature} "
                        f"等长替换 {len(PAYLOAD_ORIGINAL)}→{len(PAYLOAD_TAMPERED)}B"
                    )
                    if not case2_ok:
                        if tampered_oracle["verified"] is not False:
                            detail += "  ← 官方没发现篡改（严重）"
                        elif not content_ok:
                            detail += "  ← 改包没落到内容上"
                        else:
                            detail += "  ← 旧签名被意外剥掉了，这条就不算「未重签」"
                    bench.record(
                        2, "改包未重签", case2_ok, detail,
                        "" if case2_ok else format_oracle_output(tampered_oracle),
                    )
                    if case2_ok and not baseline_ready:
                        bench.info("注：基准包本身不被官方接受，本条「verified=False」部分来自那个问题，"
                                   "篡改检测的说服力有限")
            except (apk_zip.ApkError, apk_sign.SignError, OracleError) as exc:
                bench.record(2, "改包未重签", False, f"异常：{type(exc).__name__}: {exc}")

        # ---- 用例 3：改包 + DAH 重签，官方必须判通过（核心） -------------------
        if not tampered_ready:
            bench.record(3, "改包+DAH重签", False, "改包产物不可用（用例2 没产出可用产物）")
        else:
            signed_path = workdir / "03-resigned.apk"
            try:
                resign = apk_sign.sign_apk(
                    tampered, signed_path, key, v1=True, v2=True, align=True,
                )
                signed_oracle = run_apksig(signed_path)
                kept_tamper = apk_zip.read_entry(signed_path, PAYLOAD_ENTRY) == PAYLOAD_TAMPERED
                case3_ok = (
                    bool(signed_oracle["verified"])
                    and (signed_oracle["errors"] or 0) == 0
                    and kept_tamper
                )
                detail = (
                    f"apksig {oracle_summary(signed_oracle)} "
                    f"改后内容保留={kept_tamper} 产物={resign['bytes']}B"
                )
                if not case3_ok:
                    if not kept_tamper:
                        detail += "  ← 重签后改动丢了"
                    elif signed_oracle["verified"] is not True:
                        detail += "  ← 官方验证器拒绝了 DAH 重签的包"
                    else:
                        detail += f"  ← errors={signed_oracle['errors']} 不为 0"
                bench.record(
                    3, "改包+DAH重签", case3_ok, detail,
                    "" if case3_ok else format_oracle_output(signed_oracle),
                )
                if not case3_ok:
                    bench.info(attribution_line(tampered, key, workdir))
            except (apk_sign.SignError, apk_zip.ApkError, OracleError) as exc:
                bench.record(3, "改包+DAH重签", False, f"异常：{type(exc).__name__}: {exc}")

        # ---- 用例 4：DAH 自己的 verify 复核（只观察，永远不算失败） -------------
        try:
            if signed_path is None or not signed_path.is_file():
                bench.record(4, "DAH verify 复核", True, "无第 3 步产物可复核（本用例不参与判定）")
            else:
                dah_verdict = apk_sign.verify(signed_path)
                official = run_apksig(signed_path)
                v1_ok = (dah_verdict.get("v1") or {}).get("ok")
                v2_ok = (dah_verdict.get("v2") or {}).get("ok")
                agree = (dah_verdict.get("ok") is True) == bool(official["verified"])
                bench.record(
                    4, "DAH verify 复核", True,
                    f"DAH ok={dah_verdict.get('ok')} v1={v1_ok} v2={v2_ok} "
                    f"summary={dah_verdict.get('summary')!r} ｜ 官方 verified={official['verified']} "
                    f"（一致={agree}；本用例只观察，不计入失败）",
                )
        except Exception as exc:  # noqa: BLE001 - 观察项，任何异常都只记录
            bench.record(
                4, "DAH verify 复核", True,
                f"DAH verify 抛异常（观察项，不影响判定）：{type(exc).__name__}: {exc}",
            )

        # ---- 用例 5：走 shipped 路径（toolgroup.dispatch） ---------------------
        if not tampered_ready:
            bench.record(5, "shipped 路径", False, "改包产物不可用（用例2 没产出可用产物）")
        else:
            shipped_out = workdir / "04-shipped-signed.apk"
            try:
                sign_reply = toolgroup.dispatch({
                    "action": "decode",
                    "params": {"sub": "apk-sign", "path": str(tampered), "out": str(shipped_out)},
                    "budget_tokens": 900,
                })
                sign_text = str(sign_reply.get("text") or "")
                sign_ok = _dispatch_ok(sign_text)
                sign_written = shipped_out.is_file()
                shipped_content = (
                    apk_zip.read_entry(shipped_out, PAYLOAD_ENTRY) == PAYLOAD_TAMPERED
                    if sign_written else False
                )
                verify_reply = toolgroup.dispatch({
                    "action": "decode",
                    "params": {"sub": "apk-verify", "path": str(shipped_out)},
                    "budget_tokens": 900,
                })
                verify_text = str(verify_reply.get("text") or "")
                verify_wired = _has_verify_evidence(verify_text)
                verify_ok = _dispatch_ok(verify_text)
                shipped_oracle = run_apksig(shipped_out) if sign_written else None
                shipped_verified = bool(shipped_oracle and shipped_oracle["verified"] is True)
                # 口径：shipped 路径不仅要「接线通」，产物还必须被官方验证器接受 ——
                # 否则一条只会产出坏包的 shipped 链路也能算 PASS，失去验收意义。
                case5_ok = (
                    sign_ok and sign_written and shipped_content
                    and verify_wired and shipped_verified
                )
                detail = (
                    f"apk-sign ok={sign_ok} 产物={sign_written} 内容保留={shipped_content} ｜ "
                    f"apk-verify 跑通={verify_wired}（DAH 结论 ok={verify_ok}）｜ "
                    f"该产物官方 verified={shipped_oracle['verified'] if shipped_oracle else None}"
                )
                if not case5_ok:
                    if not sign_ok:
                        detail += "  ← apk-sign 子命令失败"
                    elif not sign_written:
                        detail += "  ← apk-sign 没写出文件"
                    elif not shipped_content:
                        detail += "  ← 产物里没有改动后的内容"
                    elif not verify_wired:
                        detail += "  ← apk-verify 接线没跑通"
                    else:
                        detail += "  ← shipped 产物被官方 apksig 拒绝"
                bench.record(
                    5, "shipped 路径", case5_ok, detail,
                    "" if case5_ok else (
                        _dispatch_excerpt("apk-sign", sign_text) + "\n"
                        + _dispatch_excerpt("apk-verify", verify_text)
                    ),
                )
            except (OracleError, apk_zip.ApkError, apk_sign.SignError) as exc:
                bench.record(5, "shipped 路径", False, f"异常：{type(exc).__name__}: {exc}")

        return _finish(bench, workdir, args, started, signed_path)
    except Exception:  # noqa: BLE001 - 脚本自己崩了也要如实报
        print("[FAIL] 脚本内部异常：")
        traceback.print_exc()
        bench.record(99, "脚本内部异常", False, "见上方 traceback")
        return _finish(bench, workdir, args, started, signed_path)
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


def _finish(
    bench: Bench,
    workdir: Path,
    args: argparse.Namespace,
    started: float,
    signed_path: Path | None,
) -> int:
    elapsed = time.perf_counter() - started
    print("-" * 96)
    print(f"total={bench.total} pass={bench.passed} fail={bench.failed}")
    if bench.infos:
        print(f"info={bench.infos}（非用例信息，不影响判定）")
    if signed_path is not None:
        suffix = "已保留" if args.keep else "随工作目录清理"
        print(f"用例3 产物：{signed_path}（{suffix}）")
    else:
        print("用例3 产物：未产出")
    print(f"工作目录：{workdir}（{'--keep 保留' if args.keep else '已清理'}）")
    if bench.failed == 0:
        print(f"结论：{bench.passed} 条用例全部通过 —— 官方 apksig 接受 DAH 的重签产物")
    else:
        print(f"结论：{bench.failed} 条用例失败 —— 见上方 [FAIL] 行与其后的仲裁器输出")
    print(f"耗时：{elapsed:.1f}s")
    print(f"退出码：{0 if bench.failed == 0 else 1}")
    return 0 if bench.failed == 0 else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    raise SystemExit(main())
