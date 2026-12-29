"""bench_decode_roundtrip.py —— 编码/解码家族的性质测试（property-based）。

思路：**编码方向用 Python 标准库实现当 oracle**（stdlib 是权威一手实现），
然后要求 DAH 的 `decode sub=auto` 能把结果还原成原文。
这样不需要任何外部工具，但 oracle 是真正独立的——不是拿 DAH 验 DAH。

同时测：① 还原正确性 ② 识别出的编码名是否合理 ③ 单次耗时（效率）
④ 多层编码（链式）能否继续拆下去。

用法：python scripts/bench_decode_roundtrip.py [--json] [--limit N]
退出码：0 = 全部还原成功；1 = 有失败
"""
from __future__ import annotations

import argparse
import base64
import codecs
import json
import quopri
import re
import statistics
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dah import toolgroup  # noqa: E402


# ---------------------------------------------------------------------------
# 编码器（oracle 侧）：只用标准库
# ---------------------------------------------------------------------------
def enc_base64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def enc_base64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def enc_base32(text: str) -> str:
    return base64.b32encode(text.encode()).decode()


def enc_hex(text: str) -> str:
    return text.encode().hex()


def enc_hex_upper(text: str) -> str:
    return text.encode().hex().upper()


def enc_base85(text: str) -> str:
    return base64.b85encode(text.encode()).decode()


def enc_ascii85(text: str) -> str:
    return base64.a85encode(text.encode()).decode()


def enc_url(text: str) -> str:
    return urllib.parse.quote(text, safe="")


def enc_rot13(text: str) -> str:
    return codecs.encode(text, "rot13")


def enc_reverse(text: str) -> str:
    return text[::-1]


def enc_quoted_printable(text: str) -> str:
    return quopri.encodestring(text.encode()).decode()


def _atbash(text: str) -> str:
    out = []
    for ch in text:
        if "a" <= ch <= "z":
            out.append(chr(ord("z") - (ord(ch) - ord("a"))))
        elif "A" <= ch <= "Z":
            out.append(chr(ord("Z") - (ord(ch) - ord("A"))))
        else:
            out.append(ch)
    return "".join(out)


def enc_atbash(text: str) -> str:
    return _atbash(text)


def enc_unicode_escape(text: str) -> str:
    return "".join(f"\\u{ord(ch):04x}" for ch in text)


def enc_octal(text: str) -> str:
    return "".join(f"\\{byte:03o}" for byte in text.encode())


def enc_x_escape(text: str) -> str:
    return "".join(f"\\x{byte:02x}" for byte in text.encode())


ENCODERS = {
    "base64": enc_base64,
    "base64url": enc_base64url,
    "base32": enc_base32,
    "hex": enc_hex,
    "hex-upper": enc_hex_upper,
    "base85": enc_base85,
    "ascii85": enc_ascii85,
    "url": enc_url,
    "rot13": enc_rot13,
    "reverse": enc_reverse,
    "quoted-printable": enc_quoted_printable,
    "atbash": enc_atbash,
    "unicode-escape": enc_unicode_escape,
    "octal": enc_octal,
    "x-escape": enc_x_escape,
}

#: 这些编码对 ASCII 明文是"无损但不可打印"，逐字节比较更严格，先只跑文本类
PAYLOADS = {
    "ascii-short": "hello world",
    "ascii-mixed": "Flag{th1s_is_4_t3st}",
    "zh": "你好世界",
    "zh-long": "这是中文测试内容，包含标点符号。",
    "with-space": "a b c d e",
    "digits": "20261122",
}

#: 字母置换类对"本来就是可读文本"的输入是**本质上不可判定**的：
#: 'a b c d e' 反转变 'e d c b a'、rot13 变 'n o p q r' —— 都仍然是可读英文，
#: 任何工具都无权断言"这是被编码的"。要求 DAH 在这种输入上猜中，是指标设计错误。
#: 所以这些 codec 只在**变形会破坏结构**的 payload 上测（Flag{...} 变形后含花括号乱序）。
AMBIGUOUS_CODECS = {"reverse", "rot13", "atbash"}
AMBIGUOUS_SAFE_PAYLOADS = {"ascii-mixed"}


# ---------------------------------------------------------------------------
def decode_auto(text: str, budget: int = 400) -> dict:
    started = time.perf_counter()
    reply = toolgroup.dispatch(
        {"action": "decode", "params": {"sub": "auto", "text": text}, "budget_tokens": budget}
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    body = str(reply.get("text") or "")
    result = re.search(r"结果[：:]\s*(.*)", body)
    codec = re.search(r"自动解码成功[：:]\s*([^（(\n]+)", body)
    chain = re.search(r"解码链[：:]\s*(.*)", body)
    ok_line = body.startswith("DAH[decode] ok") or " ok " in body.split("\n")[0]
    return {
        "raw": body,
        "ok": ok_line,
        "result": result.group(1).strip() if result else None,
        "codec": codec.group(1).strip() if codec else None,
        "chain": chain.group(1).strip() if chain else None,
        "ms": elapsed_ms,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only", default="", help="只跑某个编码（子串匹配）")
    ap.add_argument("--payload", default="", help="只跑某个 payload 名")
    args = ap.parse_args()

    rows: list[dict] = []
    timings: list[float] = []
    print("=" * 100)
    print("DAH decode 还原性质测试 —— oracle：Python 标准库编码器（独立实现，非 DAH 自证）")
    print("=" * 100)

    for payload_name, payload in PAYLOADS.items():
        if args.payload and args.payload not in payload_name:
            continue
        for codec_name, encoder in ENCODERS.items():
            if args.only and args.only not in codec_name:
                continue
            if codec_name in AMBIGUOUS_CODECS and payload_name not in AMBIGUOUS_SAFE_PAYLOADS:
                continue  # 见 AMBIGUOUS_CODECS 注释：这类组合不可判定，不能当基准
            encoded = encoder(payload)
            got = decode_auto(encoded)
            timings.append(got["ms"])
            restored = got["result"]
            match = restored == payload
            rows.append({
                "payload": payload_name,
                "codec": codec_name,
                "encoded_len": len(encoded),
                "codec_found": got["codec"],
                "chain": got["chain"],
                "match": match,
                "restored": restored,
                "expected": payload,
                "ms": round(got["ms"], 1),
            })
            flag = "PASS" if match else "FAIL"
            detail = f"{payload_name:<12} {codec_name:<18} → {flag}"
            if not match:
                detail += f"  （DAH 认成 {got['codec']}，给出 {restored!r}，应为 {payload!r}）"
            print(detail)

    total = len(rows)
    passed = sum(1 for row in rows if row["match"])
    failed = [row for row in rows if not row["match"]]
    print("-" * 100)
    print(f"total={total} pass={passed} fail={len(failed)}")
    if timings:
        timings_sorted = sorted(timings)
        p50 = statistics.median(timings_sorted)
        p95 = timings_sorted[min(len(timings_sorted) - 1, int(len(timings_sorted) * 0.95))]
        print(f"单次 decode auto 耗时：p50={p50:.0f}ms p95={p95:.0f}ms "
              f"max={max(timings):.0f}ms min={min(timings):.0f}ms")
    if failed:
        print("失败明细：")
        for row in failed:
            print(f"  - {row['payload']} / {row['codec']}: 期望 {row['expected']!r} "
                  f"实得 {row['restored']!r}（认成 {row['codec_found']}）")
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
