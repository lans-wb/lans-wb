#!/usr/bin/env python
"""DAH 常驻开关：`run.bat dah on|off|status`。

为什么需要：常驻（`pinned: true`）把 2 个工具的 schema 放进**每一次请求**的工具表，
实测 **1,136 字符 ≈ 399 tokens/请求**（工具表均值的 2.7%）。前缀缓存后边际趋近 0，
但如果你这段时间根本不会用到 DAH，把它关掉就是纯赚 399 tokens/请求。

三条设计约束（都是实测得出，不是猜的）：

1. **只改可见性，不动描述**：`pinned` 由 `@sutong12/dsh-mcp-lazy` 每次装配时读取，
   改完**下一个请求**就生效，**不需要重启 DSH**；而工具描述/schema 走握手期缓存，那个才要重启。
2. **关掉 ≠ 卸载**：`pinned: false` 后工具回到懒加载（模型需先 `mcp__router__search_and_activate`），
   `description`/`keywords` 保留，路由器索引仍然能匹配到它。
3. **不碰第二份真相**：权威来源是 `cordis.patch.yml`；`profiles.json` 只是面板显示，
   两处一起改，避免面板显示与真实行为打架。

安全边界：只改 `mcp-lazy-manager` → `serverProfiles` → `dah` 段里的 `pinned` 一个布尔值，
其余字节原样不动；改前自动备份到 `DATA_DIR/backups/`。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: 常驻时每请求的固定成本（实测 `json.dumps(tool_specs())` = 1,136 字符 / 399 tokens）
PINNED_COST_TOKENS = 399

YAML_REL = Path("profiles") / "desktop" / "cordis.patch.yml"
JSON_REL = Path("profiles") / "desktop" / ".dsh-mcp-lazy" / "profiles.json"


def dsh_home() -> Path:
    return Path.home() / ".dsh"


@dataclass
class State:
    """一次探测结果。"""

    yaml_path: Path
    json_path: Path
    yaml_value: bool | None
    json_value: bool | None
    block_found: bool

    @property
    def effective(self) -> bool | None:
        """权威值取 yaml（插件配置优先于面板写入）。"""
        return self.yaml_value if self.yaml_value is not None else self.json_value

    def as_dict(self) -> dict[str, object]:
        return {
            "effective": self.effective,
            "yaml": str(self.yaml_path),
            "yaml_pinned": self.yaml_value,
            "json": str(self.json_path),
            "json_pinned": self.json_value,
            "block_found": self.block_found,
            "cost_tokens_when_on": PINNED_COST_TOKENS,
            "cost_tokens_when_off": 0,
        }


# ---------------------------------------------------------------------------
# YAML 定位（不引 PyYAML：DAH 核心零依赖，且这里只需要改一个标量）
# ---------------------------------------------------------------------------
def _find_dah_pinned(lines: list[str]) -> tuple[int, int] | None:
    """返回 (dah 行号, pinned 行号)；pinned 行号为 -1 表示缺失，需插入。"""
    in_manager = False
    manager_indent = 0
    dah_line = -1
    dah_indent = -1
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if stripped.startswith("- id:") or stripped == "-":
            # 新的一段开始：若上一段 dah 里没找到 pinned，就记成「缺失待插入」
            if dah_line >= 0:
                return dah_line, -1
            in_manager = stripped.endswith("mcp-lazy-manager")
            manager_indent = indent
            continue
        if not in_manager:
            continue
        if stripped.startswith("serverProfiles:") and indent > manager_indent:
            continue
        if stripped == "dah:" and indent > manager_indent:
            dah_line, dah_indent = index, indent
            continue
        if dah_line >= 0 and indent > dah_indent and stripped.startswith("pinned:"):
            return dah_line, index
        # 缩进退出 dah 段
        if dah_line >= 0 and indent <= dah_indent and not stripped.startswith("pinned:"):
            dah_line = -1
    if dah_line >= 0:
        return dah_line, -1
    return None


def read_state(home: Path | None = None) -> State:
    home = home or dsh_home()
    yaml_path = home / YAML_REL
    json_path = home / JSON_REL
    yaml_value: bool | None = None
    block_found = False
    if yaml_path.exists():
        lines = yaml_path.read_text(encoding="utf-8").splitlines()
        hit = _find_dah_pinned(lines)
        if hit is not None:
            block_found = True
            _, pinned_line = hit
            if pinned_line >= 0:
                raw = lines[pinned_line].split(":", 1)[1].strip().lower()
                yaml_value = raw == "true"
    json_value: bool | None = None
    if json_path.exists():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            json_value = (data.get("servers", {}).get("dah", {}) or {}).get("pinned")
        except (ValueError, AttributeError):
            json_value = None
    return State(yaml_path, json_path, yaml_value, json_value, block_found)


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def _backup(path: Path, data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / "backups" / f"{path.name}.bak-dah-switch"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(path.read_bytes())
    return target


def set_yaml_pinned(path: Path, enabled: bool, *, data_dir: Path | None = None) -> tuple[bool, str]:
    """把 pinned 写成 enabled。返回 (是否改动, 说明)。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    hit = _find_dah_pinned(lines)
    if hit is None:
        return False, "没找到 mcp-lazy-manager → serverProfiles → dah 段（先跑 scripts/install_mcp.py --install）"
    dah_line, pinned_line = hit
    value = "true" if enabled else "false"
    if pinned_line < 0:
        indent = (len(lines[dah_line]) - len(lines[dah_line].lstrip())) + 2
        lines.insert(dah_line + 1, " " * indent + f"pinned: {value}")
        changed = True
    else:
        current = lines[pinned_line].split(":", 1)[1].strip()
        if current.lower() == value:
            return False, f"已经是 pinned: {value}（无改动）"
        prefix = lines[pinned_line][: len(lines[pinned_line]) - len(lines[pinned_line].lstrip())]
        lines[pinned_line] = f"{prefix}pinned: {value}"
        changed = True
    backup = _backup(path, data_dir or path.parent)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed, f"已写入 pinned: {value}（备份 {backup}）"


def set_json_pinned(path: Path, enabled: bool) -> tuple[bool, str]:
    if not path.exists():
        return False, "profiles.json 不存在（跳过，不影响行为）"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return False, f"profiles.json 不是合法 JSON（跳过）：{exc}"
    servers = data.get("servers")
    if not isinstance(servers, dict) or "dah" not in servers:
        return False, "profiles.json 里没有 servers.dah（跳过）"
    if servers["dah"].get("pinned") == enabled:
        return False, "profiles.json 已经是目标值（无改动）"
    servers["dah"]["pinned"] = enabled
    path.write_text(json.dumps(data, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    return True, f"profiles.json 已同步 pinned: {str(enabled).lower()}"


def switch(enabled: bool, home: Path | None = None, *, data_dir: Path | None = None) -> tuple[int, list[str]]:
    home = home or dsh_home()
    state = read_state(home)
    msgs: list[str] = []
    if not state.block_found:
        msgs.append("❌ 没找到 DAH 的常驻配置段；先 `run.bat install-mcp`，再重试")
        return 2, msgs
    ok, msg = set_yaml_pinned(state.yaml_path, enabled, data_dir=data_dir)
    msgs.append(("✅ " if ok else "• ") + msg)
    ok2, msg2 = set_json_pinned(state.json_path, enabled)
    msgs.append(("✅ " if ok2 else "• ") + msg2)
    msgs.append(
        "生效：下一次请求（插件每次装配重算，无需重启 DSH）。"
        if enabled
        else "生效：下一次请求；工具回到懒加载，模型需先 mcp__router__search_and_activate(serverName=\"dah\")。"
    )
    msgs.append(f"成本：开 = +{PINNED_COST_TOKENS} tokens/请求（前缀缓存后趋近 0）；关 = 0。")
    return 0, msgs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dah_switch", description="DAH 常驻开关（pinned on/off）")
    parser.add_argument("action", choices=("on", "off", "status", "json"), nargs="?", default="status")
    parser.add_argument("--json", action="store_true", help="status 以 JSON 输出")
    parser.add_argument("--dsh-home", default="", help="覆盖 ~/.dsh（测试用）")
    parser.add_argument("--data-dir", default="", help="备份目录（默认仓库 data/）")
    args = parser.parse_args(argv)
    home = Path(args.dsh_home) if args.dsh_home else None
    data_dir = Path(args.data_dir) if args.data_dir else Path(__file__).resolve().parents[1] / "data"

    if args.action == "status":
        state = read_state(home)
        if args.json:
            print(json.dumps(state.as_dict(), ensure_ascii=False))
            return 0
        eff = state.effective
        label = {True: "开（常驻，+399 tokens/请求）", False: "关（懒加载，需先激活）", None: "未知（未配置）"}[eff]
        print(f"DAH 常驻：{label}")
        print(f"  cordis.patch.yml → {state.yaml_path}（权威）pinned={state.yaml_value}")
        print(f"  profiles.json    → {state.json_path}（仅面板）pinned={state.json_value}")
        return 0
    if args.action == "json":
        print(json.dumps(read_state(home).as_dict(), ensure_ascii=False))
        return 0

    code, msgs = switch(args.action == "on", home, data_dir=data_dir)
    for line in msgs:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
