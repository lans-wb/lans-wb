"""把 DAH gateway 注册进 DSH 桌面 profile 的模型选择器（OWNED BY teammate: front-half）。

背景：DSH 的「模型」只是一个说 OpenAI 协议的 HTTP 端点（`api: openai-completions`），
所以 DAH 的确定性 gateway（`http://127.0.0.1:8092/v1`）可以被注册成 provider，出现在模型
选择器里；但它不是 LLM，不会调用任何模型。

本脚本把一段 provider 配置用标记注释包起来，幂等插入 `cordis.patch.yml` 的
`- id: llm-pi-ai` → `config:` → `providers:` 下（保持用户文件其余字节不变）：

    # >>> dah-model（由 scripts/install_model.py 管理；删除本标记段即可回滚）
    dah-core:
      displayName: DAH 确定性内核（本地，非 LLM）
      ...
    # <<< dah-model

用法（纯标准库；默认桌面 profile，可用 --patch/DSH_PROFILE_PATCH 覆盖）：
    python scripts/install_model.py --check          # 校验配置 + gateway /v1/models 可达（JSON，严格退出码）
    python scripts/install_model.py --install        # 备份 → 插入 → 自动 --check；已安装则拒绝（exit 3）
    python scripts/install_model.py --remove         # 备份 → 删除标记段（未安装则 exit 0）
    python scripts/install_model.py --print-block    # 只打印 provider YAML 片段

保证：
- 纯标准库（YAML 校验优先 PyYAML，缺失时用 profile 里的 Node `yaml` 包子进程）；
- 文本级插入，不整体重排 YAML；UTF-8 无 BOM；改前自动备份
  `<文件>.bak-dah-model-YYYYmmdd-HHMMSS`；
- 退出码：0=成功/已就绪，1=检查未通过，2=配置/锚点错误，3=已安装（拒绝重复插入）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

#: 标记注释（删除本段即可回滚）
BEGIN_MARKER = "# >>> dah-model"
END_MARKER = "# <<< dah-model"
#: 桌面 profile 的 patch 文件（DSH 的 provider 配置在这里）
DEFAULT_PROFILE_PATCH = Path.home() / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
#: 环境变量：覆盖 patch 路径（测试/headless profile 用）
PATCH_ENV = "DSH_PROFILE_PATCH"
#: provider/模型的固定契约（模型 id / 端口已定，不要改）
PLUGIN_ID = "llm-pi-ai"
PROVIDER_KEY = "dah-core"
MODEL_IDS: tuple[str, ...] = ("dah-core", "dah-core-brief")
GATEWAY_BASE_URL = "http://127.0.0.1:8092/v1"
GATEWAY_MODELS_URL = GATEWAY_BASE_URL + "/models"
#: 备份后缀（时间戳格式 YYYYmmdd-HHMMSS）
BACKUP_TAG = ".bak-dah-model-"
#: 退出码
EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_CONFIG_ERROR = 2
EXIT_ALREADY_INSTALLED = 3
#: 默认 provider 键缩进（`providers:` 为 4 空格时，provider 键 6 空格；实际按文件动态对齐）
DEFAULT_PROVIDER_INDENT = 6
#: gateway 探测超时（秒）
GATEWAY_TIMEOUT_S = 3.0
#: Node yaml 包候选路径（PyYAML 不可用时兜底）
_NODE_YAML_CANDIDATES: tuple[Path, ...] = (
    Path.home() / ".dsh" / "profiles" / "desktop" / "node_modules" / "yaml",
    Path.home() / ".dsh" / "profiles" / "node_modules" / "yaml",
)

_EXIT_HINTS = {
    EXIT_OK: "成功/已就绪",
    EXIT_CHECK_FAILED: "检查未通过（见 checks）",
    EXIT_CONFIG_ERROR: "配置/锚点错误（见 error）",
    EXIT_ALREADY_INSTALLED: "已安装（先 --remove 再重装）",
}

#: provider 片段相对缩进（0 = provider 键；实际插入时统一加 base indent）。
#: 字段固定：模型 id / 端口不要改；`headers.Authorization` 是 pi-ai openai-completions 的占位凭据。
_BLOCK_RELATIVE: tuple[str, ...] = (
    f"{BEGIN_MARKER}（由 scripts/install_model.py 管理；删除本标记段即可回滚）",
    f"{PROVIDER_KEY}:",
    "  displayName: DAH 确定性内核（本地，非 LLM）",
    "  api: openai-completions",
    f"  baseURL: {GATEWAY_BASE_URL}",
    "  headers:",
    "    Authorization: Bearer dah-local",
    "  compat:",
    "    maxTokensField: max_tokens",
    "    supportsDeveloperRole: false",
    "  models:",
    "    - id: dah-core",
    "      name: DAH Core（思考可见）",
    "      contextWindow: 262144",
    "      maxTokens: 8192",
    "      input:",
    "        - text",
    "      reasoningEfforts:",
    '        "off":',
    "        high: high",
    "    - id: dah-core-brief",
    "      name: DAH Core Brief（只出结论）",
    "      contextWindow: 262144",
    "      maxTokens: 8192",
    "      input:",
    "        - text",
    "      reasoningEfforts: false",
    END_MARKER,
)

_LLM_ENTRY_RE = re.compile(r"^(?P<indent>[ \t]*)-[ \t]+id:[ \t]*" + re.escape(PLUGIN_ID) + r"[ \t]*$")
_PROVIDERS_RE = re.compile(r"^(?P<indent>[ \t]*)providers:[ \t]*(?P<extra>.*)$")
_NEXT_TOP_ITEM_RE = re.compile(r"^[ \t]*-[ \t]+")
_BACKUP_RE = re.compile(re.escape(BACKUP_TAG) + r"\d{8}-\d{6}$")


class InstallError(RuntimeError):
    """安装/检查失败（带可读原因与退出码建议）。"""

    def __init__(self, message: str, *, code: int = EXIT_CONFIG_ERROR) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# 路径 / 文本读写（保持字节一致）
# ---------------------------------------------------------------------------
def resolve_patch_path(patch: str | Path | None = None) -> Path:
    """解析目标 patch 路径：显式参数 > DSH_PROFILE_PATCH 环境变量 > 桌面默认路径。"""
    if patch:
        return Path(patch).expanduser()
    env_value = os.environ.get(PATCH_ENV, "").strip()
    if env_value:
        return Path(env_value).expanduser()
    return DEFAULT_PROFILE_PATCH


def _read_patch(path: Path) -> dict[str, Any]:
    """读取 patch：返回 {lines, newline, trailing, text, bytes}（行尾/尾换行原样保留）。"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InstallError(f"读取 DSH 配置失败: {path}（{exc}）", code=EXIT_CONFIG_ERROR) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InstallError(f"DSH 配置不是 UTF-8: {path}（{exc}）", code=EXIT_CONFIG_ERROR) from exc
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing = text.endswith(("\n", "\r"))
    return {
        "path": path,
        "lines": text.splitlines(),
        "newline": newline,
        "trailing": trailing,
        "text": text,
        "bytes": raw,
    }


def _render(lines: list[str], newline: str, trailing: bool) -> bytes:
    """把行列表还原成字节（与读取时同样的行尾/尾换行；UTF-8 无 BOM）。"""
    body = newline.join(lines)
    if trailing and lines:
        body += newline
    return body.encode("utf-8")


def _write_patch(path: Path, lines: list[str], newline: str, trailing: bool) -> None:
    """原子写回 patch（临时文件 + os.replace，utf-8 无 BOM）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _render(lines, newline, trailing)
    temp = path.with_name(f"{path.name}.dah-model-tmp")
    try:
        temp.write_bytes(content)
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def backup_patch(path: Path, *, timestamp: str | None = None) -> Path:
    """备份 patch 为 `<文件>.bak-dah-model-YYYYmmdd-HHMMSS`，返回备份路径。"""
    stamp = timestamp or time.strftime("%Y%m%d-%H%M%S")
    target = path.with_name(path.name + BACKUP_TAG + stamp)
    try:
        shutil.copy2(path, target)
    except OSError as exc:
        raise InstallError(f"备份失败: {target}（{exc}）", code=EXIT_CONFIG_ERROR) from exc
    return target


# ---------------------------------------------------------------------------
# 标记段 / 锚点定位
# ---------------------------------------------------------------------------
def build_block(base_indent: int = DEFAULT_PROVIDER_INDENT) -> list[str]:
    """生成要插入的 provider YAML 片段（行列表，缩进 = base_indent + 相对缩进）。"""
    prefix = " " * max(0, int(base_indent))
    return [f"{prefix}{line}" if line else "" for line in _BLOCK_RELATIVE]


def find_marker_block(lines: list[str]) -> tuple[int, int] | None:
    """返回 (begin_idx, end_idx)（含标记行）；数量不合法/缺失返回 None。"""
    begins = [index for index, line in enumerate(lines) if line.strip().startswith(BEGIN_MARKER)]
    ends = [index for index, line in enumerate(lines) if line.strip().startswith(END_MARKER)]
    if len(begins) != 1 or len(ends) != 1:
        return None
    if begins[0] >= ends[0]:
        return None
    return begins[0], ends[0]


def find_llm_block(lines: list[str]) -> tuple[int, int]:
    """返回 `- id: llm-pi-ai` 条目的行范围 [start, end)（按缩进判断块结束）。"""
    start = -1
    indent = 0
    for index, line in enumerate(lines):
        match = _LLM_ENTRY_RE.match(line)
        if match:
            start = index
            indent = len(match.group("indent"))
            break
    if start < 0:
        raise InstallError(f"配置里找不到 `- id: {PLUGIN_ID}` 条目，无法确定 providers 位置", code=EXIT_CONFIG_ERROR)
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if not line.strip():
            continue
        current_indent = len(line) - len(line.lstrip(" \t"))
        if current_indent <= indent and _NEXT_TOP_ITEM_RE.match(line):
            end = index
            break
    return start, end


def find_providers_anchor(lines: list[str]) -> tuple[int, int]:
    """在 llm-pi-ai 块内找 `providers:`，返回 (行号, providers 缩进)。"""
    start, end = find_llm_block(lines)
    for index in range(start + 1, end):
        match = _PROVIDERS_RE.match(lines[index])
        if match:
            extra = (match.group("extra") or "").strip()
            if extra and not extra.startswith("#"):
                raise InstallError(
                    f"`providers:` 是行内写法（{lines[index].strip()}），本脚本只支持块写法，请先改成多行映射",
                    code=EXIT_CONFIG_ERROR,
                )
            return index, len(match.group("indent"))
    raise InstallError(f"`- id: {PLUGIN_ID}` 下找不到 `providers:` 配置块", code=EXIT_CONFIG_ERROR)


def is_installed(lines: list[str]) -> bool:
    """标记段是否存在（数量不合法时也算存在，交给 check 报错）。"""
    return any(line.strip().startswith(BEGIN_MARKER) for line in lines)


# ---------------------------------------------------------------------------
# install / remove
# ---------------------------------------------------------------------------
def install(patch_path: Path) -> dict[str, Any]:
    """幂等安装 provider 片段；已安装返回 exit 3（不重复插入）。"""
    info = _read_patch(patch_path)
    lines: list[str] = list(info["lines"])
    if is_installed(lines):
        raise InstallError(
            f"已存在 `{BEGIN_MARKER}` 标记段（不重复插入）；如需重装先运行 --remove",
            code=EXIT_ALREADY_INSTALLED,
        )
    anchor, providers_indent = find_providers_anchor(lines)
    base_indent = providers_indent + 2
    block = build_block(base_indent)
    new_lines = [*lines[: anchor + 1], *block, *lines[anchor + 1 :]]
    backup = backup_patch(patch_path)
    _write_patch(patch_path, new_lines, info["newline"], info["trailing"])
    result = {
        "ok": True,
        "action": "install",
        "patch": str(patch_path),
        "backup": str(backup),
        "provider": PROVIDER_KEY,
        "models": list(MODEL_IDS),
        "base_indent": base_indent,
        "inserted_lines": len(block),
        "note": "DSH 重启后模型选择器才会出现 DAH Core；不要自动重启用户 DSH。",
    }
    result["check"] = check(patch_path)
    return result


def remove(patch_path: Path) -> dict[str, Any]:
    """删除标记段（含标记行与紧随空行）；未安装时 exit 0。"""
    info = _read_patch(patch_path)
    lines: list[str] = list(info["lines"])
    markers = find_marker_block(lines)
    if not is_installed(lines):
        return {
            "ok": True,
            "action": "remove",
            "patch": str(patch_path),
            "removed": False,
            "detail": "未安装（没有 dah-model 标记段），无需删除",
        }
    if markers is None:
        raise InstallError(
            f"标记段不完整（begin/end 各需恰好一处），请人工检查后删除：{patch_path}",
            code=EXIT_CONFIG_ERROR,
        )
    begin, end = markers
    remove_end = end + 1
    # 删除紧随其后的一个空行（本脚本插入段没有空行；兼容历史手工插入）
    if remove_end < len(lines) and not lines[remove_end].strip():
        remove_end += 1
    new_lines = [*lines[:begin], *lines[remove_end:]]
    backup = backup_patch(patch_path)
    _write_patch(patch_path, new_lines, info["newline"], info["trailing"])
    return {
        "ok": True,
        "action": "remove",
        "patch": str(patch_path),
        "removed": True,
        "removed_lines": remove_end - begin,
        "backup": str(backup),
        "residual_markers": [
            line for line in _read_patch(patch_path)["lines"] if "dah-model" in line
        ],
    }


# ---------------------------------------------------------------------------
# YAML 校验（PyYAML 优先；否则 Node yaml 包）
# ---------------------------------------------------------------------------
def _pyyaml_module():
    try:
        import yaml  # type: ignore
    except ImportError:
        return None
    return yaml


def _parse_with_pyyaml(text: str) -> tuple[Any, str]:
    """PyYAML 解析（自定义 loader 忽略 DSH 的 `!!js` 自定义标签）。"""
    yaml = _pyyaml_module()
    if yaml is None:
        raise RuntimeError("PyYAML 不可用")

    class _PatchLoader(yaml.SafeLoader):
        pass

    # DSH patch 支持 `disabled: !!js process.platform === 'win32'` 这类自定义标签；
    # 校验结构时把未知 2002 标签当作标量值（不执行任何 JS）。
    _PatchLoader.add_multi_constructor(
        "tag:yaml.org,2002:", lambda loader, suffix, node: getattr(node, "value", None)
    )
    try:
        return yaml.load(text, Loader=_PatchLoader), "pyyaml"
    except yaml.YAMLError as exc:  # type: ignore[attr-defined]
        raise RuntimeError(f"PyYAML 解析失败: {exc}") from exc


def _node_yaml_module_path() -> Path | None:
    env_value = os.environ.get("DAH_NODE_YAML", "").strip()
    candidates = ([Path(env_value)] if env_value else []) + list(_NODE_YAML_CANDIDATES)
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "package.json").is_file():
            return candidate
    return None


def _parse_with_node(text: str) -> tuple[Any, str]:
    """Node `yaml` 包子进程解析（PyYAML 缺失时兜底；DSH profile 自带该包）。"""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node 不可用（PATH 里没有 node）")
    module_path = _node_yaml_module_path()
    if module_path is None:
        raise RuntimeError("找不到 profile 里的 node_modules/yaml 包")
    script = (
        "try { const YAML = require(process.env.DAH_YAML_MODULE);"
        " const data = YAML.parse(process.env.DAH_PATCH_TEXT);"
        " process.stdout.write(JSON.stringify({ok:true, data})); }"
        " catch (e) { process.stdout.write(JSON.stringify({ok:false, error:String(e && e.message || e)})); }"
    )
    env = dict(os.environ)
    env["DAH_YAML_MODULE"] = str(module_path)
    env["DAH_PATCH_TEXT"] = text
    try:
        completed = subprocess.run(
            [node, "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Node yaml 调用失败: {exc}") from exc
    payload = (completed.stdout or "").strip()
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Node yaml 输出非 JSON: {payload[:200] or completed.stderr[:200]}") from exc
    if not parsed.get("ok"):
        raise RuntimeError(f"Node yaml 解析失败: {parsed.get('error')}")
    return parsed.get("data"), "node-yaml"


def load_yaml_document(text: str) -> tuple[Any, str]:
    """解析 YAML 文本；返回 (数据, backend)。PyYAML 不可用时自动用 Node yaml。"""
    errors: list[str] = []
    for parser in (_parse_with_pyyaml, _parse_with_node):
        try:
            return parser(text)
        except RuntimeError as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - 解析后端不允许把异常抛给 CLI
            errors.append(f"{type(exc).__name__}: {exc}")
    raise InstallError("YAML 解析不可用：" + " | ".join(errors), code=EXIT_CONFIG_ERROR)


def find_provider_in_yaml(data: Any) -> tuple[dict[str, Any] | None, str]:
    """在解析结果里定位 llm-pi-ai.config.providers.dah-core；返回 (provider, problem)。"""
    if not isinstance(data, list):
        return None, f"patch 顶层应为 YAML 列表（实际 {type(data).__name__}）"
    plugin = next((item for item in data if isinstance(item, dict) and item.get("id") == PLUGIN_ID), None)
    if plugin is None:
        return None, f"找不到 id={PLUGIN_ID} 的插件条目"
    config = plugin.get("config")
    if not isinstance(config, dict):
        return None, f"{PLUGIN_ID}.config 不是映射"
    providers = config.get("providers")
    if not isinstance(providers, dict):
        return None, f"{PLUGIN_ID}.config.providers 不是映射"
    provider = providers.get(PROVIDER_KEY)
    if not isinstance(provider, dict):
        return None, f"providers 下没有 {PROVIDER_KEY} provider"
    return provider, ""


def _validate_provider_structure(provider: dict[str, Any]) -> list[str]:
    """校验 provider 结构与固定契约（模型 id / baseURL / api / models）。"""
    problems: list[str] = []
    if str(provider.get("api") or "") != "openai-completions":
        problems.append(f"api 应为 openai-completions（实际 {provider.get('api')!r}）")
    base_url = str(provider.get("baseURL") or "")
    if base_url.rstrip("/") != GATEWAY_BASE_URL.rstrip("/"):
        problems.append(f"baseURL 应为 {GATEWAY_BASE_URL}（实际 {base_url!r}）")
    if not str(provider.get("displayName") or "").strip():
        problems.append("缺少 displayName")
    headers = provider.get("headers")
    if not isinstance(headers, dict) or not str(headers.get("Authorization") or "").strip():
        problems.append("缺少 headers.Authorization（pi-ai openai-completions 需要占位凭据）")
    models = provider.get("models")
    if not isinstance(models, list):
        problems.append("models 不是列表")
        return problems
    ids = [str(item.get("id") or "") for item in models if isinstance(item, dict)]
    if set(ids) != set(MODEL_IDS):
        problems.append(f"模型 id 应为 {list(MODEL_IDS)}（实际 {ids}）")
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = str(model.get("id") or "")
        if model_id not in MODEL_IDS:
            continue
        for key in ("name", "contextWindow", "maxTokens"):
            if model.get(key) in (None, ""):
                problems.append(f"模型 {model_id} 缺少 {key}")
        if model.get("input") != ["text"]:
            problems.append(f"模型 {model_id} 的 input 应为 [text]")
        if model_id == "dah-core-brief" and model.get("reasoningEfforts") is not False:
            problems.append("dah-core-brief 的 reasoningEfforts 应为 false")
        if model_id == "dah-core" and not isinstance(model.get("reasoningEfforts"), dict):
            problems.append("dah-core 的 reasoningEfforts 应为映射（off/high）")
    return problems


# ---------------------------------------------------------------------------
# gateway 探测
# ---------------------------------------------------------------------------
def probe_gateway(url: str = GATEWAY_MODELS_URL, *, timeout: float = GATEWAY_TIMEOUT_S) -> dict[str, Any]:
    """GET gateway /v1/models；失败返回结构化 detail（不抛异常）。"""
    result: dict[str, Any] = {"ok": False, "url": url, "status": None, "model_ids": [], "detail": ""}
    request = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 本地地址
            result["status"] = int(getattr(response, "status", 0) or 0)
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        result["status"] = int(exc.code)
        result["detail"] = f"HTTP {exc.code}（{url}）"
        return result
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        result["detail"] = f"不可达（{url}）：{type(exc).__name__}: {reason}"
        return result
    except (json.JSONDecodeError, ValueError) as exc:
        result["detail"] = f"返回不是 JSON（{url}）：{exc}"
        return result
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        keys = sorted(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        result["detail"] = f"响应缺少 data 数组（实际顶层: {keys}）；可能不是 DAH gateway"
        return result
    ids: list[str] = []
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
        elif isinstance(item, str):
            ids.append(item)
    result["model_ids"] = ids
    missing = [model_id for model_id in MODEL_IDS if model_id not in ids]
    if missing:
        result["detail"] = (
            f"data 里缺少 {missing}（实际 ids={ids[:6]}）；"
            "端口 8092 可能被其它服务占用，或 DAH gateway 未启动"
        )
        return result
    result["ok"] = True
    result["detail"] = f"gateway 可达，data 含 {list(MODEL_IDS)}"
    return result


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------
def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": str(detail)}


def check(patch_path: Path, *, gateway_probe=None) -> dict[str, Any]:
    """校验 patch + provider 结构 + YAML 可解析 + gateway /v1/models；返回 JSON 结构。"""
    probe = gateway_probe or probe_gateway
    checks: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "ok": False,
        "action": "check",
        "patch": str(patch_path),
        "installed": False,
        "yaml_backend": "",
        "checks": checks,
        "gateway": {},
    }
    if not patch_path.is_file():
        checks.append(_check("patch_file", False, f"找不到 DSH 配置: {patch_path}"))
        return result
    checks.append(_check("patch_file", True, str(patch_path)))
    try:
        info = _read_patch(patch_path)
    except InstallError as exc:
        checks.append(_check("read", False, exc.message))
        return result
    lines = info["lines"]
    try:
        anchor, providers_indent = find_providers_anchor(lines)
        entry_start, entry_end = find_llm_block(lines)
    except InstallError as exc:
        checks.append(_check("anchor", False, exc.message))
        anchor = -1
        providers_indent = 0
        entry_start, entry_end = -1, -1
    else:
        checks.append(_check("anchor", True, f"providers 在第 {anchor + 1} 行（缩进 {providers_indent}）"))
    markers = find_marker_block(lines)
    result["installed"] = markers is not None
    if markers is None:
        checks.append(_check("markers", False, "未找到唯一的 dah-model 标记段（尚未安装或标记被破坏）"))
    else:
        begin, end = markers
        block_ok = True
        detail_parts = [f"标记段 {begin + 1}-{end + 1} 行"]
        if entry_start >= 0 and not (entry_start < begin < end < entry_end):
            block_ok = False
            detail_parts.append("标记段不在 llm-pi-ai 块内")
        if anchor >= 0:
            expected_prefix = " " * (providers_indent + 2)
            if not lines[begin].startswith(expected_prefix) or lines[end].startswith(" ") and not lines[end].startswith(expected_prefix):
                block_ok = False
                detail_parts.append(f"标记段缩进未对齐 provider 键（应为 {providers_indent + 2} 空格）")
            if not any(line.strip().startswith(f"{PROVIDER_KEY}:") for line in lines[begin : end + 1]):
                block_ok = False
                detail_parts.append(f"标记段内缺少 {PROVIDER_KEY}:")
            if not any("baseURL:" in line for line in lines[begin : end + 1]):
                block_ok = False
                detail_parts.append("标记段内缺少 baseURL")
        checks.append(_check("markers", block_ok, "；".join(detail_parts)))

    yaml_ok = False
    try:
        data, backend = load_yaml_document(info["text"])
        result["yaml_backend"] = backend
        checks.append(_check("yaml_parse", True, f"YAML 可解析（backend={backend}）"))
        yaml_ok = True
    except InstallError as exc:
        checks.append(_check("yaml_parse", False, exc.message))
        data = None
    if yaml_ok:
        provider, problem = find_provider_in_yaml(data)
        if provider is None:
            checks.append(_check("provider", False, problem))
        else:
            problems = _validate_provider_structure(provider)
            checks.append(
                _check(
                    "provider",
                    not problems,
                    f"providers.{PROVIDER_KEY} 已声明；模型 {list(MODEL_IDS)}"
                    if not problems
                    else "；".join(problems),
                )
            )

    gateway = probe()
    result["gateway"] = gateway
    gateway_ok = bool(gateway.get("ok"))
    checks.append(
        _check(
            "gateway_models",
            gateway_ok,
            str(gateway.get("detail") or ""),
        )
    )
    result["ok"] = all(item["ok"] for item in checks)
    result["exit_hint"] = _EXIT_HINTS[EXIT_OK if result["ok"] else EXIT_CHECK_FAILED]
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_model.py",
        description="把 DAH gateway 注册进 DSH 桌面 profile 的模型 provider（幂等，可回滚）",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="校验配置 + gateway /v1/models（JSON，严格退出码）")
    group.add_argument("--install", action="store_true", help="插入 provider 片段（已安装则拒绝）")
    group.add_argument("--remove", action="store_true", help="删除 provider 标记段")
    group.add_argument("--print-block", action="store_true", help="只打印 provider YAML 片段")
    parser.add_argument("--patch", default="", help="patch 文件路径（默认桌面 profile；也可用 DSH_PROFILE_PATCH）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    patch_path = resolve_patch_path(args.patch or None)
    if args.print_block:
        print("\n".join(build_block(DEFAULT_PROVIDER_INDENT)))
        return EXIT_OK
    try:
        if args.install:
            result = install(patch_path)
            _print_json(result)
            return EXIT_OK
        if args.remove:
            _print_json(remove(patch_path))
            return EXIT_OK
        result = check(patch_path)
        _print_json(result)
        return EXIT_OK if result["ok"] else EXIT_CHECK_FAILED
    except InstallError as exc:
        _print_json({"ok": False, "action": "install" if args.install else "remove", "patch": str(patch_path),
                     "error": exc.message, "exit_code": exc.code, "hint": _EXIT_HINTS.get(exc.code, "")})
        return int(exc.code)
    except Exception as exc:  # noqa: BLE001 - CLI 不允许把异常抛给调用方
        _print_json({"ok": False, "action": "unknown", "patch": str(patch_path),
                     "error": f"{type(exc).__name__}: {exc}", "exit_code": EXIT_CONFIG_ERROR})
        return EXIT_CONFIG_ERROR


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
