"""端到端验证：DSH（headless CLI）把 DAH 当模型真实跑通。

用法：
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\e2e_model.py --dry-run   # 只写 patch + 校验配置合成（不需 gateway）
    <slm2-root>\\.venv\\Scripts\\python.exe scripts\\e2e_model.py             # 真实跑 headless（需 gateway 8092 在线）

流程（真实模式）：
    1) 写 patch.yml（provider: dah-core + agent-default-model）；
    2) `dsh --dump-config` preflight 校验配置合成；
    3) 检查 gateway http://127.0.0.1:8092/v1/models 可达且含 dah-core；
    4) 记录 data/gateway_requests.jsonl 行数 before；
    5) 在 data/tmp_model_e2e/workspace/ 下运行 headless 任务，落盘 stdout/stderr；
    6) 解析 NDJSON 事件、检查硬断言，写 data/bench/model_e2e.json 并打印中文摘要。

退出码：
    0 全部硬断言通过（dry-run 表示 patch/config 就绪）
    1 脚本内部未预期错误
    2 gateway 不可达/缺少 dah-core（先启动 `python -m dah.gateway --port 8092`）
    3 找不到 DSH CLI（检查 DSH_CLI 环境变量或默认路径）
    4 patch/dump-config preflight 失败
    5 headless 执行失败或硬断言未通过（报告 ok=false，不伪造成功）

只依赖 Python 标准库；不修改本文件之外的源码，仅写 data/tmp_model_e2e/ 与 data/bench/model_e2e.json。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 路径/常量
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]
TMP_DIR = ROOT / "data" / "tmp_model_e2e"
PATCH_PATH = TMP_DIR / "patch.yml"
WORKSPACE = TMP_DIR / "workspace"
STDOUT_PATH = TMP_DIR / "stdout.ndjson"
STDERR_PATH = TMP_DIR / "stderr.txt"
DUMP_STDOUT_PATH = TMP_DIR / "dump_config.stdout.txt"
DUMP_STDERR_PATH = TMP_DIR / "dump_config.stderr.txt"
REPORT_PATH = ROOT / "data" / "bench" / "model_e2e.json"
GATEWAY_LOG = ROOT / "data" / "gateway_requests.jsonl"
GATEWAY_MODELS_URL = "http://127.0.0.1:8092/v1/models"
DEFAULT_DSH_CLI = r"<dsh-install>\resources\runtime\cli\bin\dsh.cmd"
DEFAULT_TASK = "分析这个报错：ModuleNotFoundError: No module named 'requests'"
FATAL_STRINGS = (
    "Stream ended without finish_reason",
    "MISSING_CREDENTIAL",
    "UNKNOWN_MODEL",
    "Connection refused",
)

#: 退出码（与模块 docstring 保持一致）
EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_GATEWAY = 2
EXIT_DSH_MISSING = 3
EXIT_PREFLIGHT = 4
EXIT_RUN_FAILED = 5

#: patch YAML：两条 entry（完整 provider 片段 + 默认模型指向 dah-core）。
#: 缩进必须保持 6 空格（providers 下），与 DSH headless profile 的 config 结构一致。
PATCH_YAML = """- id: llm-pi-ai
  config:
    providers:
      dah-core:
        displayName: DAH 确定性内核（本地，非 LLM）
        api: openai-completions
        baseURL: http://127.0.0.1:8092/v1
        headers:
          Authorization: Bearer dah-local
        compat:
          maxTokensField: max_tokens
          supportsDeveloperRole: false
        models:
          - id: dah-core
            name: DAH Core（思考可见）
            contextWindow: 262144
            maxTokens: 8192
            input:
              - text
            reasoningEfforts:
              "off":
              high: high
          - id: dah-core-brief
            name: DAH Core Brief（只出结论）
            contextWindow: 262144
            maxTokens: 8192
            input:
              - text
            reasoningEfforts: false
- id: agent-default-model
  config:
    provider: dah-core
    model: dah-core
"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def log(message: str) -> None:
    """打印进度（中文，带 [e2e] 前缀）。"""

    print(f"[e2e] {message}", flush=True)


def _now_iso() -> str:
    """当前时间（秒精度 ISO 文本，用于报告，不参与断言）。"""

    return datetime.now().isoformat(timespec="seconds")


def _write_text(path: Path, content: str) -> None:
    """UTF-8 无 BOM 写文本（统一换行符为 \\n，保证确定性）。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _line_count(path: Path) -> int:
    """统计非空行数（gateway 请求日志行数 before/after）。"""

    if not path.is_file():
        return 0
    count = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


def _tail(text: str, limit: int = 800) -> str:
    """取文本尾部（报告里放 stderr 尾部诊断）。"""

    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def _resolve_dsh_cli() -> tuple[Path | None, str]:
    """解析 DSH CLI 路径：环境变量 DSH_CLI > 默认路径 > PATH 中的 dsh。"""

    env_value = os.environ.get("DSH_CLI", "").strip()
    if env_value:
        candidate = Path(env_value)
        if candidate.is_file():
            return candidate, ""
        return None, f"环境变量 DSH_CLI 指向的文件不存在：{env_value}"
    candidate = Path(DEFAULT_DSH_CLI)
    if candidate.is_file():
        return candidate, ""
    found = shutil.which("dsh")
    if found:
        return Path(found), ""
    return None, (
        "找不到 DSH CLI：默认路径不存在且 PATH 中没有 dsh。"
        f"默认路径={DEFAULT_DSH_CLI}；可用环境变量 DSH_CLI 指定 dsh.cmd 完整路径。"
    )


def _display_command(command: list[str]) -> str:
    """把参数列表拼成可复制的 Windows 命令行（带引号）。"""

    return subprocess.list2cmdline(command)


def _run(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    label: str,
) -> subprocess.CompletedProcess[str]:
    """运行子进程并捕获文本输出（Windows .cmd 需要 shell=True）。"""

    log(f"{label}：{_display_command(command)}")
    return subprocess.run(
        command,
        shell=True,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )


# ---------------------------------------------------------------------------
# preflight：patch + dump-config + gateway
# ---------------------------------------------------------------------------
def write_patch() -> Path:
    """写 patch.yml 到 data/tmp_model_e2e/ 并返回路径。"""

    _write_text(PATCH_PATH, PATCH_YAML)
    log(f"写入 patch：{PATCH_PATH}")
    return PATCH_PATH


def check_dump_config(dsh_cli: Path, patch_path: Path, *, timeout: float = 120) -> tuple[bool, str]:
    """运行 `dsh --dump-config` 并断言配置合成含 dah-core 关键字段。

    返回 (是否通过, 诊断文本)；diagnostic 里包含退出码与缺失标记。
    """

    command = [str(dsh_cli), "--profile", "headless", "--patch", str(patch_path), "--dump-config"]
    try:
        completed = _run(command, cwd=TMP_DIR, timeout=timeout, label="配置合成（--dump-config）")
    except subprocess.TimeoutExpired:
        return False, f"dump-config 超时（>{timeout}s）"
    except OSError as exc:
        return False, f"dump-config 启动失败：{exc}"
    _write_text(DUMP_STDOUT_PATH, completed.stdout or "")
    _write_text(DUMP_STDERR_PATH, completed.stderr or "")
    output = completed.stdout or ""
    markers = ("provider: dah-core", "model: dah-core", "dah-core:")
    missing = [marker for marker in markers if marker not in output]
    if completed.returncode != 0:
        return False, f"dump-config 退出码={completed.returncode}；stderr 尾部：{_tail(completed.stderr, 400)}"
    if missing:
        return False, f"dump-config 输出缺少标记：{missing}；stdout 尾部：{_tail(output, 500)}"
    log(
        f"配置断言通过：provider: dah-core / model: dah-core / dah-core:（stdout {len(output)} 字符）"
    )
    return True, ""


def check_gateway() -> tuple[bool, list[str], str]:
    """检查 gateway /v1/models 可达且包含 dah-core；返回 (ok, model_ids, error)。"""

    try:
        with urllib.request.urlopen(GATEWAY_MODELS_URL, timeout=5) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        return False, [], f"gateway 不可达（{GATEWAY_MODELS_URL}）：{exc}"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, [], f"gateway /v1/models 返回非 JSON：{exc}；响应尾部：{_tail(raw, 300)}"
    data = payload.get("data") if isinstance(payload, dict) else None
    model_ids = [
        str(item.get("id"))
        for item in (data or [])
        if isinstance(item, dict) and item.get("id")
    ]
    if "dah-core" not in model_ids:
        return (
            False,
            model_ids,
            "gateway 已在线但 /v1/models 缺少 dah-core"
            f"（当前：{model_ids}）；8092 可能被其它服务占用（如 llama-server）或 gateway 未就绪",
        )
    log(f"gateway 在线：{GATEWAY_MODELS_URL} → models={model_ids}")
    return True, model_ids, ""


# ---------------------------------------------------------------------------
# NDJSON 解析
# ---------------------------------------------------------------------------
def _collect_strings(node: Any, out: list[str]) -> None:
    """递归收集事件里的所有字符串叶子（事件字段名可能不同）。"""

    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            _collect_strings(value, out)
    elif isinstance(node, list):
        for value in node:
            _collect_strings(value, out)


def _has_key(node: Any, keys: set[str]) -> bool:
    """递归判断事件里是否出现指定字段名。"""

    if isinstance(node, dict):
        if any(key in node for key in keys):
            return True
        return any(_has_key(value, keys) for value in node.values())
    if isinstance(node, list):
        return any(_has_key(value, keys) for value in node)
    return False


def parse_ndjson(stdout_text: str) -> dict[str, Any]:
    """解析 headless stdout NDJSON：全文、事件计数、答案候选。

    返回 dict：full_text / event_lines / bad_lines / thinking_events / text_events /
    parsed_chars / answer_text。
    """

    strings: list[str] = []
    answer_parts: list[str] = []
    event_lines = 0
    bad_lines = 0
    thinking_events = 0
    text_events = 0
    for raw_line in (stdout_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            bad_lines += 1
            strings.append(line)
            continue
        event_lines += 1
        leaves: list[str] = []
        _collect_strings(event, leaves)
        strings.extend(leaves)
        etype = str(event.get("type") or "").lower()
        # DSH headless 事件：{"type":"thinking","text":...} / {"type":"text","text":...} /
        # {"type":"final","text":...}。优先按 type 计数，避免把 thinking 的 text 字段
        # 误算成正文；老版本事件没有 type 时退回字段探测。
        if etype == "thinking" or (not etype and _has_key(event, {"thinking", "reasoning"})):
            thinking_events += 1
        if etype == "text" or (not etype and _has_key(event, {"text"})):
            text_events += 1
            answer_parts.extend(leaves)
    full_text = "\n".join(strings)
    answer_text = "\n".join(answer_parts) if answer_parts else full_text
    return {
        "full_text": full_text,
        "event_lines": event_lines,
        "bad_lines": bad_lines,
        "thinking_events": thinking_events,
        "text_events": text_events,
        "parsed_chars": len(full_text),
        "answer_text": answer_text,
    }


def build_hard_checks(
    *,
    dsh_exit: int,
    gateway_before: int,
    gateway_after: int,
    full_text: str,
    stderr_text: str,
) -> list[dict[str, Any]]:
    """构造硬断言列表（与任务书 4 条一致，全部 true 才 ok）。"""

    combined = f"{full_text}\n{stderr_text}"
    found_fatal = [marker for marker in FATAL_STRINGS if marker in combined]
    mentions = [word for word in ("DAH", "确定性") if word in full_text]
    return [
        {
            "name": "dsh_exit_0",
            "ok": dsh_exit == 0,
            "detail": f"dsh 退出码={dsh_exit}",
        },
        {
            "name": "gateway_requests_increased",
            "ok": gateway_after > gateway_before,
            "detail": f"{gateway_before} -> {gateway_after}（{GATEWAY_LOG}）",
        },
        {
            "name": "answer_mentions_dah",
            "ok": bool(mentions),
            "detail": f"命中={mentions}" if mentions else "全文未出现 DAH/确定性",
        },
        {
            "name": "no_fatal_error_strings",
            "ok": not found_fatal,
            "detail": f"命中错误串={found_fatal}" if found_fatal else "未出现致命错误串",
        },
    ]


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
def write_report(report: dict[str, Any]) -> Path:
    """写 data/bench/model_e2e.json（UTF-8 无 BOM，缩进 2）。"""

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return REPORT_PATH


def print_summary(report: dict[str, Any]) -> None:
    """终端打印中文 JSON 摘要（不打印全量正文）。"""

    hard = report.get("hard_checks") or []
    summary = {
        "ok": report.get("ok"),
        "dsh_exit": report.get("dsh_exit"),
        "duration_s": report.get("duration_s"),
        "gateway_requests": {
            "before": report.get("gateway_requests_before"),
            "after": report.get("gateway_requests_after"),
        },
        "event_lines": report.get("event_lines"),
        "thinking_events": report.get("thinking_events"),
        "text_events": report.get("text_events"),
        "parsed_chars": report.get("parsed_chars"),
        "hard_checks": hard,
        "stdout_path": report.get("stdout_path"),
        "stderr_path": report.get("stderr_path"),
        "report_path": str(REPORT_PATH),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


# ---------------------------------------------------------------------------
# dry-run / 真实模式
# ---------------------------------------------------------------------------
def dry_run(dsh_cli: Path, task: str) -> int:
    """只写 patch + dump-config 校验，不要求 gateway、不启动 agent。"""

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    patch_path = write_patch()
    log("开始配置合成 preflight（--dump-config）")
    ok, diagnostic = check_dump_config(dsh_cli, patch_path)
    if not ok:
        print(f"[错误] patch/config preflight 失败：{diagnostic}", file=sys.stderr, flush=True)
        return EXIT_PREFLIGHT
    real_command = [str(dsh_cli), "--profile", "headless", "--patch", str(patch_path), "--json", task]
    print("将执行的真实命令：", flush=True)
    print(f'  "{dsh_cli}" --profile headless --patch "{patch_path}" --json "{task}"', flush=True)
    print(f"（等价参数列表：{_display_command(real_command)}）", flush=True)
    print(
        "dry-run 通过：patch 与 config 就绪；gateway 在线后执行 `python scripts/e2e_model.py` 做真实端到端。",
        flush=True,
    )
    return EXIT_OK


def real_run(dsh_cli: Path, task: str, timeout: float) -> int:
    """真实跑 headless：gateway preflight → 执行 → 解析 → 硬断言 → 落盘报告。"""

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    patch_path = write_patch()

    log("preflight：网关 /v1/models")
    gateway_ok, model_ids, gateway_error = check_gateway()
    if not gateway_ok:
        print(
            f"[错误] {gateway_error}\n"
            "下一步：先启动 gateway 后重试，例如：\n"
            "  <slm2-root>\\.venv\\Scripts\\python.exe -m dah.gateway --port 8092\n"
            "若 8092 被其它服务（如 llama-server）占用，请先停止占用进程再启动 DAH gateway。\n"
            "然后重新执行：<slm2-root>\\.venv\\Scripts\\python.exe scripts\\e2e_model.py",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_GATEWAY

    log("preflight：配置合成（--dump-config）")
    dump_ok, diagnostic = check_dump_config(dsh_cli, patch_path)
    if not dump_ok:
        print(f"[错误] patch/config preflight 失败：{diagnostic}", file=sys.stderr, flush=True)
        return EXIT_PREFLIGHT

    gateway_before = _line_count(GATEWAY_LOG)
    log(f"gateway 请求日志 before={gateway_before}（{GATEWAY_LOG}）")

    command = [str(dsh_cli), "--profile", "headless", "--patch", str(patch_path), "--json", task]
    log(f"真实任务：{task}")
    started = time.perf_counter()
    try:
        completed = _run(command, cwd=WORKSPACE, timeout=timeout, label="headless 真实执行")
    except subprocess.TimeoutExpired as exc:
        duration_s = round(time.perf_counter() - started, 2)
        stdout_text = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr_text = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        stderr_text = f"{stderr_text}\n[e2e] headless 超时（>{timeout}s）".strip()
        _write_text(STDOUT_PATH, stdout_text or "")
        _write_text(STDERR_PATH, stderr_text)
        parsed = parse_ndjson(stdout_text)
        gateway_after = _line_count(GATEWAY_LOG)
        hard_checks = build_hard_checks(
            dsh_exit=-1,
            gateway_before=gateway_before,
            gateway_after=gateway_after,
            full_text=parsed["full_text"],
            stderr_text=stderr_text,
        )
        report = {
            "ok": False,
            "dsh_exit": -1,
            "duration_s": duration_s,
            "gateway_requests_before": gateway_before,
            "gateway_requests_after": gateway_after,
            "event_lines": parsed["event_lines"],
            "parsed_chars": parsed["parsed_chars"],
            "thinking_events": parsed["thinking_events"],
            "text_events": parsed["text_events"],
            "hard_checks": hard_checks,
            "sample_text": parsed["answer_text"][:800],
            "stdout_path": str(STDOUT_PATH),
            "stderr_path": str(STDERR_PATH),
            "generated_at": _now_iso(),
            "task": task,
            "command": _display_command(command),
            "error_tail": _tail(stderr_text, 800),
        }
        write_report(report)
        print_summary(report)
        print(f"[错误] headless 超时：已如实落盘并写报告 {REPORT_PATH}", file=sys.stderr, flush=True)
        return EXIT_RUN_FAILED
    except OSError as exc:
        print(f"[错误] 启动 headless 失败：{exc}", file=sys.stderr, flush=True)
        return EXIT_RUN_FAILED

    duration_s = round(time.perf_counter() - started, 2)
    stdout_text = completed.stdout or ""
    stderr_text = completed.stderr or ""
    _write_text(STDOUT_PATH, stdout_text)
    _write_text(STDERR_PATH, stderr_text)
    log(
        f"headless 结束：退出码={completed.returncode}，耗时={duration_s}s，"
        f"stdout={len(stdout_text)} 字符，stderr={len(stderr_text)} 字符"
    )

    gateway_after = _line_count(GATEWAY_LOG)
    log(f"gateway 请求日志 after={gateway_after}")
    parsed = parse_ndjson(stdout_text)
    hard_checks = build_hard_checks(
        dsh_exit=completed.returncode,
        gateway_before=gateway_before,
        gateway_after=gateway_after,
        full_text=parsed["full_text"],
        stderr_text=stderr_text,
    )
    ok = all(item["ok"] for item in hard_checks)
    report = {
        "ok": ok,
        "dsh_exit": completed.returncode,
        "duration_s": duration_s,
        "gateway_requests_before": gateway_before,
        "gateway_requests_after": gateway_after,
        "event_lines": parsed["event_lines"],
        "parsed_chars": parsed["parsed_chars"],
        "thinking_events": parsed["thinking_events"],
        "text_events": parsed["text_events"],
        "hard_checks": hard_checks,
        "sample_text": parsed["answer_text"][:800],
        "stdout_path": str(STDOUT_PATH),
        "stderr_path": str(STDERR_PATH),
        "generated_at": _now_iso(),
        "task": task,
        "command": _display_command(command),
        "bad_lines": parsed["bad_lines"],
        "gateway_models": model_ids,
        "error_tail": _tail(stderr_text, 800) if not ok else "",
    }
    write_report(report)
    print_summary(report)
    if not ok:
        print(
            f"[错误] 硬断言未全部通过：详见 {REPORT_PATH} 与 {STDERR_PATH}",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_RUN_FAILED
    print(f"[e2e] 通过：DSH(headless) → gateway → DAH 真实端到端成功；报告 {REPORT_PATH}", flush=True)
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """解析参数并分派 dry-run / 真实模式。"""

    parser = argparse.ArgumentParser(
        prog="e2e_model.py",
        description="DSH headless 把 DAH 当模型用的端到端验证（纯标准库）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只写 patch 并校验 dump-config，不启动 agent/gateway")
    parser.add_argument("--task", default=DEFAULT_TASK, help=f"headless 任务文本（默认：{DEFAULT_TASK}）")
    parser.add_argument("--timeout", type=float, default=300.0, help="headless 执行超时秒数（默认 300）")
    parser.add_argument("--dsh", default="", help="DSH CLI 路径（优先级：--dsh > DSH_CLI > 默认路径 > PATH）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.dsh:
        candidate = Path(args.dsh)
        if not candidate.is_file():
            print(f"[错误] --dsh 指定的文件不存在：{args.dsh}", file=sys.stderr, flush=True)
            return EXIT_DSH_MISSING
        dsh_cli: Path | None = candidate
        dsh_error = ""
    else:
        dsh_cli, dsh_error = _resolve_dsh_cli()
    if dsh_cli is None:
        print(f"[错误] {dsh_error}", file=sys.stderr, flush=True)
        return EXIT_DSH_MISSING

    log(f"DSH CLI：{dsh_cli}")
    log(f"任务：{args.task}")
    try:
        if args.dry_run:
            return dry_run(dsh_cli, args.task)
        return real_run(dsh_cli, args.task, args.timeout)
    except KeyboardInterrupt:
        print("[错误] 已中断（KeyboardInterrupt），未伪造结果。", file=sys.stderr, flush=True)
        return EXIT_UNEXPECTED
    except Exception as exc:  # noqa: BLE001 - 兜底：不吞错误，打印诊断
        print(f"[错误] 未预期异常：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return EXIT_UNEXPECTED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
