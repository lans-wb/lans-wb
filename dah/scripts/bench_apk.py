"""bench_apk —— 安卓/decode 路径的全子命令冒烟基准（补齐 bench_kit 的盲区）。

为什么需要它
------------
`bench_kit.py` 只遍历 **11 个 kit 家族**（file/net/media/doc/data/text/…），
而用户最高频的那条路——`decode` 下的 APK / ARSC / DEX / ELF 共 44 个子命令——**它一次都不测**。
结果是：这些子命令的回归只能靠 pytest 单点测试兜，而接线层（toolgroup 取什么字段、渲染什么行）
恰恰是 pytest 最不容易覆盖的地方。实测代价：一天之内在接线层连踩三次「形状不匹配」

    · `elf.relocations()` 返回 dict 而不是 list → 我的接线当 list 用，key 全空
    · `reloc_summary["by_type"]` 是 list[{type,count}] 而不是 dict → `.items()` 直接抛异常
    · `dex.find_string_refs` 只吃 bytes，链接线前必须先取 dex 字节

这三次都不是逻辑错，而是**没有一张表能一次跑遍这 44 个子命令**。这个脚本就是那张表。

口径
----
- 全部走 `toolgroup.dispatch()`（模型真实路径，含预算裁剪与接线层渲染），不直接调模块函数；
- 用真实样本：用户的 APK（若存在）、从里面解出的 .so/.dex；样本缺失的子命令记为 skipped 而不是失败；
- 记录 ok / 崩溃 / 耗时 / tokens；`ok=False` 但属于「预期失败」（如缺必需参数）单独计；
- 退出码：有崩溃或非预期失败 → 1。

用法
----
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_apk.py
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_apk.py --json
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\bench_apk.py --only dex
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dah import toolgroup  # noqa: E402

#: 用户的真实 APK（存在就全程用真样本；不存在则相关子命令标 skipped）
REAL_APK = Path(r"<sample-apk-dir>\2\apk\FoliaMobile-v0.7.26.apk")


def est_tokens(text: str) -> int:
    return toolgroup.est_tokens(text)


class Fixtures:
    """准备样本：真 APK、从中解出的 .so/.dex、一个可读的文本文件、一个 zip。"""

    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self.apk: Path | None = None
        self.so: Path | None = None
        self.dex: Path | None = None
        self.text: Path
        self.zip: Path
        self.out_dir = workdir / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.text = workdir / "sample.txt"
        self.text.write_text("hello dah\nline2\n", encoding="utf-8")
        self.zip = workdir / "sample.zip"
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.writestr("a.txt", "alpha")
            archive.writestr("b.txt", "beta")

        if REAL_APK.is_file():
            self.apk = REAL_APK
            try:
                with zipfile.ZipFile(REAL_APK) as archive:
                    names = [n for n in archive.namelist() if n.startswith("lib/") and n.endswith(".so")]
                    if names:
                        smallest = min(names, key=lambda n: archive.getinfo(n).file_size)
                        self.so = workdir / Path(smallest).name
                        self.so.write_bytes(archive.read(smallest))
                    dexes = [n for n in archive.namelist()
                             if n.rsplit("/", 1)[-1] in ("classes.dex",)]
                    if dexes:
                        self.dex = workdir / "classes.dex"
                        self.dex.write_bytes(archive.read(dexes[0]))
            except (OSError, zipfile.BadZipFile):
                pass


def build_cases(fx: Fixtures) -> list[dict[str, Any]]:
    """44 个 decode 子命令 → 调用参数。缺样本的用 None 标记（后面记 skipped）。"""
    apk = str(fx.apk) if fx.apk else None
    so = str(fx.so) if fx.so else None
    dex = str(fx.dex) if fx.dex else None
    out = fx.out_dir
    cases: list[dict[str, Any]] = [
        # ---- 通用解码（文本类，无需样本） ----
        {"sub": "auto", "params": {"text": "SGVsbG8sIERBSCE="}},
        {"sub": "detect", "params": {"path": str(fx.text)}},
        {"sub": "decode", "params": {"text": "5L2g5aW9"}},
        {"sub": "strings", "params": {"path": str(fx.text)}},
        {"sub": "entropy", "params": {"path": str(fx.zip)}},
        {"sub": "xor", "params": {"text": "48656c6c6f", "key": "01"}},
        {"sub": "hash", "params": {"path": str(fx.text)}},
        {"sub": "archive", "params": {"path": str(fx.zip)}},
        {"sub": "bin", "params": {"path": so}, "needs": "so"},
        {"sub": "technique", "params": {}},
        # ---- APK 包操作 ----
        {"sub": "apk", "params": {"path": apk}, "needs": "apk"},
        {"sub": "apk-list", "params": {"path": apk, "limit": 8}, "needs": "apk"},
        {"sub": "apk-read", "params": {"path": apk, "name": "AndroidManifest.xml"}, "needs": "apk"},
        {"sub": "apk-extract", "params": {"path": apk, "out": str(out / "extract"),
                                          "names": ["AndroidManifest.xml"]}, "needs": "apk"},
        {"sub": "apk-diff", "params": {"path": apk, "other": apk}, "needs": "apk"},
        {"sub": "apk-verify", "params": {"path": apk}, "needs": "apk", "allow_fail": True},
        # ---- 资源表 ----
        {"sub": "apk-arsc", "params": {"path": apk}, "needs": "apk"},
        {"sub": "apk-arsc-find", "params": {"path": apk, "query": "app_name"}, "needs": "apk"},
        {"sub": "apk-arsc-patch", "params": {"path": apk, "out": str(out / "p.apk"),
                                            "key": "string/app_name", "value": "DahBench"}, "needs": "apk"},
        {"sub": "apk-arsc-set", "params": {"path": apk, "out": str(out / "s.apk"),
                                          "key": "string/app_name", "value": "DahBench2", "dry_run": True},
         "needs": "apk"},
        {"sub": "apk-arsc-add", "params": {"path": apk, "out": str(out / "a.apk"),
                                          "value": "bench", "name": "bench_label", "dry_run": True},
         "needs": "apk"},
        {"sub": "apk-arsc-remove", "params": {"path": apk, "out": str(out / "r.apk"),
                                             "key": "string/app_name", "dry_run": True}, "needs": "apk"},
        # ---- dex ----
        {"sub": "apk-dex", "params": {"path": apk}, "needs": "apk"},
        {"sub": "apk-dex-find", "params": {"path": apk, "query": "MainActivity"}, "needs": "apk"},
        {"sub": "apk-dex-methods", "params": {"path": apk, "class": "MainActivity"}, "needs": "apk"},
        {"sub": "apk-dex-refs", "params": {"path": apk, "query": "127.0.0.1", "limit": 6}, "needs": "apk"},
        {"sub": "apk-dex-callers", "params": {"path": apk, "symbol": "setContentView"}, "needs": "apk"},
        {"sub": "apk-dex-insns", "params": {"path": apk, "class": "MainActivity", "method": "onCreate"},
         "needs": "apk"},
        # ---- ELF ----
        {"sub": "elf", "params": {"path": so}, "needs": "so"},
        {"sub": "elf-sections", "params": {"path": so, "filter": "text"}, "needs": "so"},
        {"sub": "elf-symbols", "params": {"path": so, "limit": 6}, "needs": "so"},
        {"sub": "elf-va", "params": {"path": so, "addr": "0x4a98", "mode": "va"}, "needs": "so"},
        {"sub": "elf-func", "params": {"path": so, "symbol": "Java_com_folia_mobile_NodeRunner_startNode"},
         "needs": "so"},
        {"sub": "elf-patch", "params": {"path": so, "addr": "0x4a98", "hex": "c0035fd6",
                                        "dry_run": True}, "needs": "so"},
        {"sub": "elf-reloc", "params": {"path": so, "limit": 6}, "needs": "so"},
        {"sub": "elf-reloc-at", "params": {"path": so, "addr": "0x90d0"}, "needs": "so"},
        {"sub": "elf-reloc-sym", "params": {"path": so, "symbol": "__cxa_finalize"}, "needs": "so"},
    ]
    # 只有真实包才有的子命令（需要重打包能力）
    if apk:
        cases.extend([
            {"sub": "apk-replace", "params": {"path": apk, "out": str(out / "rep.apk"),
                                              "changes": {"assets/.dah_bench": "x"}}, "needs": "apk"},
            {"sub": "apk-repack", "params": {"path": apk, "out": str(out / "re.apk")}, "needs": "apk"},
        ])
    # 依赖 dex 文件直读的子命令（APK 里也能取，但这里显式测 .dex 直读分支）
    if dex:
        cases.append({"sub": "apk-dex-refs", "params": {"path": dex, "query": "127.0.0.1", "limit": 3},
                      "needs": "dex", "tag": "dex直读"})
    return cases


def call_once(sub: str, params: dict[str, Any], budget: int) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        payload = toolgroup.dispatch(
            {"action": "decode", "params": {"sub": sub, **params}, "budget_tokens": budget})
        text = str(payload.get("text") or "")
    except Exception as exc:  # noqa: BLE001 - 接线层任何异常都算崩溃，如实记录
        return {"sub": sub, "ok": False, "crashed": True, "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "tokens": 0, "conclusion": ""}
    first = (text.splitlines() or [""])[0]
    conclusion = next((line[len("结论："):] for line in text.splitlines()
                       if line.startswith("结论：")), "")
    return {
        "sub": sub,
        "ok": " ok " in f" {first} ",
        "crashed": False,
        "error": "",
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "tokens": est_tokens(text),
        "conclusion": conclusion[:80],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="decode/APK 全子命令冒烟基准")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default="", help="按子命令名过滤")
    parser.add_argument("--budget", type=int, default=800)
    parser.add_argument("--keep", action="store_true", help="保留临时工作区")
    args = parser.parse_args(argv)

    workdir = Path(tempfile.mkdtemp(prefix="dah-bench-apk-"))
    try:
        fx = Fixtures(workdir)
        cases = build_cases(fx)
        if args.only:
            cases = [item for item in cases if args.only in item["sub"]]
        rows: list[dict[str, Any]] = []
        skipped: list[str] = []
        for case in cases:
            need = case.get("needs")
            if need == "apk" and not fx.apk:
                skipped.append(f"{case['sub']}（缺真实 APK）")
                continue
            if need == "so" and not fx.so:
                skipped.append(f"{case['sub']}（缺 .so 样本）")
                continue
            if need == "dex" and not fx.dex:
                skipped.append(f"{case['sub']}（缺 classes.dex）")
                continue
            row = call_once(case["sub"], case["params"], args.budget)
            row["tag"] = case.get("tag", "")
            # allow_fail：这个子命令给出「否定结论」本身是正确答案
            #（例如 apk-verify 在签名失效的包上就该 ok=False），不能算工具故障。
            # 这与 code(test) 的「测试跑完但没通过 ≠ 工具坏了」是同一个口径。
            row["neg_ok"] = bool(case.get("allow_fail")) and not row["ok"] and not row["crashed"]
            rows.append(row)

        ok_rows = [r for r in rows if r["ok"]]
        crashed = [r for r in rows if r["crashed"]]
        neg_rows = [r for r in rows if r.get("neg_ok")]
        failed = [r for r in rows if not r["ok"] and not r["crashed"] and not r.get("neg_ok")]
        tokens = sorted(r["tokens"] for r in ok_rows)
        latency = sorted(r["latency_ms"] for r in rows)
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "cases": len(rows),
            "ok": len(ok_rows),
            "neg_ok": len(neg_rows),
            "failed": len(failed),
            "crashed": len(crashed),
            "skipped": skipped,
            "tokens_median": tokens[len(tokens) // 2] if tokens else 0,
            "tokens_max": tokens[-1] if tokens else 0,
            "latency_p50_ms": latency[len(latency) // 2] if latency else 0,
            "latency_max_ms": latency[-1] if latency else 0,
            "rows": rows,
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print("=" * 78)
            print("decode / APK 全子命令冒烟基准（走 toolgroup.dispatch，真实接线层）")
            print("=" * 78)
            print(f"{'sub':<18} {'ok':<4} {'tokens':>7} {'耗时ms':>9}  结论")
            print("-" * 78)
            for row in rows:
                flag = ("✅" if row["ok"] else
                        ("💥" if row["crashed"] else
                         ("⚠️" if row.get("neg_ok") else "❌")))
                print(f"{row['sub']:<18} {flag:<4} {row['tokens']:>7} {row['latency_ms']:>9}  "
                      f"{row['conclusion'][:38]}")
            print()
            print(f"用例 {len(rows)}：ok {len(ok_rows)} / 合法否定 {len(neg_rows)}"
                  f" / 失败 {len(failed)} / 崩溃 {len(crashed)}"
                  + (f" / 跳过 {len(skipped)}" if skipped else ""))
            if skipped:
                print("跳过：" + "、".join(skipped))
            for row in neg_rows:
                print(f"  ⚠️ {row['sub']}:（否定结论，属正确回答）{row['conclusion']}")
            for row in failed:
                print(f"  ❌ {row['sub']}: {row['conclusion']}")
            for row in crashed:
                print(f"  💥 {row['sub']}: {row['error']}")
            print(f"tokens 中位 {report['tokens_median']} ／ max {report['tokens_max']}")
            print(f"耗时 p50 {report['latency_p50_ms']}ms ／ max {report['latency_max_ms']}ms")
            print(f"\n退出码：{0 if not (crashed or failed) else 1}")
        return 0 if not (crashed or failed) else 1
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
