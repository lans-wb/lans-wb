"""设计系统桥：直读 DSH 插件 `dsh-ui-ux-pro-max` 的离线设计数据（不调 LLM、不调云端）。

数据来源（本机真实路径，可被环境变量覆盖）：
    DAH_DESIGN_DATA                       # index.json 的绝对路径（或它的 data/ 目录）
    ~/.dsh/profiles/*/node_modules/dsh-ui-ux-pro-max/data/index.json
    ~/.dsh/profiles/node_modules/dsh-ui-ux-pro-max/data/index.json

数据是插件内置的离线快照（MIT 许可；上游 nextlevelbuilder/ui-ux-pro-max-skill，
index.json 里记录 upstream/upstreamRef/generated 元信息，可直接审计）。

对外契约（**字段名固定**，exec-gen 按这个结构生成页面，不要改名）：
    load_catalog() -> dict
        {ok, source, version, generated, upstream, builtin, warning,
         counts, domains{style,color,...}, styles, colors, typography, landing, ux, products, charts}
    recommend(query, *, product_type="", style="", platform="web") -> dict
        {ok, source, version,
         style{name, keywords, best_for},
         palette{background, surface, text, muted, primary, accent, border, on_primary, on_accent},
         fonts{heading, body, google_fonts_url},
         layout{landing_pattern, section_order},
         ux_rules[3],                    # 每条 {issue, severity, do, dont, category, platform, no}
         tokens{spacing, radius, shadow, font_weight, font_heading, font_body, max_width},
         warning?}                       # 仅内置回退时出现
    css_vars(system) -> str              # 传入 recommend() 结果（或查询字符串），返回 :root { --bg: ... }
    token_bundle(query) -> dict          # recommend + css 的薄封装

确定性：
- 打分 = 关键词命中权重和，平局按数据里的 "No" 升序；同输入同输出（不随机、不含时间）；
- 中文查询先按内置中文→英文术语映射（长词优先）再参与英文语料匹配；
- 数据缺失/损坏：回退内置 3 套调色板，`source="builtin"` + `warning`，不抛异常。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

#: 数据环境变量名
DATA_ENV = "DAH_DESIGN_DATA"
#: 相对 profiles 根目录的 glob（按字符串排序后取第一个能加载成功的）
_PROFILE_GLOBS: tuple[str, ...] = (
    "*/node_modules/dsh-ui-ux-pro-max/data/index.json",
    "node_modules/dsh-ui-ux-pro-max/data/index.json",
)
#: 数据集格式标识（用于判断是不是拿到正确的 index.json）
_EXPECTED_FORMAT = "ui-ux-pro-max-database"
#: 结果契约里 palette 的字段顺序（固定，exec-gen 依赖）
PALETTE_KEYS: tuple[str, ...] = (
    "background",
    "surface",
    "text",
    "muted",
    "primary",
    "accent",
    "border",
    "on_primary",
    "on_accent",
)
#: tokens 契约字段
TOKEN_KEYS: tuple[str, ...] = (
    "spacing",
    "radius",
    "shadow",
    "font_weight",
    "font_heading",
    "font_body",
    "max_width",
)
#: 默认最大宽度（设计令牌的确定常量，写进 tokens.max_width）
DEFAULT_MAX_WIDTH = "1200px"
#: tokens 默认值（数据缺字段时使用，写入契约前会说明来源由数据/默认决定）
_TOKEN_DEFAULTS: dict[str, str] = {
    "spacing": "1rem",
    "radius": "8px",
    "shadow": "0 1px 2px rgba(0, 0, 0, 0.06)",
    "font_weight": "400-700",
}
#: ux 结果条数
UX_RULE_COUNT = 3
#: 每个域最多取多少候选参与打分（性能：数据最多 192 条/域，无需截断）
_MAX_CANDIDATES = 400
#: 中文 → 英文术语映射（长词优先匹配；覆盖产品类型/风格/气质常用词）
_CHINESE_HINTS: dict[str, tuple[str, ...]] = {
    "数据看板": ("dashboard", "analytics", "data"),
    "数据大屏": ("dashboard", "data", "realtime"),
    "仪表盘": ("dashboard", "analytics"),
    "后台管理": ("dashboard", "admin", "saas"),
    "管理后台": ("dashboard", "admin", "saas"),
    "财务": ("finance", "financial", "fintech", "accounting"),
    "理财": ("fintech", "finance", "crypto"),
    "金融": ("fintech", "finance", "financial"),
    "记账": ("finance", "budget", "personal"),
    "电商": ("e-commerce", "commerce", "shop"),
    "商城": ("e-commerce", "commerce", "shop"),
    "购物": ("e-commerce", "commerce", "shop"),
    "美妆": ("beauty", "cosmetics"),
    "化妆品": ("beauty", "cosmetics"),
    "护肤": ("beauty", "skincare", "wellness"),
    "疗愈": ("wellness", "spa", "calm", "healing"),
    "健康": ("health", "healthcare", "wellness"),
    "医疗": ("healthcare", "medical", "health"),
    "医院": ("healthcare", "medical"),
    "教育": ("education", "educational", "learning"),
    "课程": ("education", "learning", "course"),
    "学习": ("education", "learning"),
    "游戏": ("gaming", "game"),
    "电玩": ("gaming", "game"),
    "社交": ("social", "community"),
    "社区": ("social", "community"),
    "内容": ("content", "media", "editorial"),
    "媒体": ("media", "editorial", "news"),
    "新闻": ("news", "media", "editorial"),
    "旅行": ("travel", "tourism"),
    "旅游": ("travel", "tourism"),
    "酒店": ("hotel", "hospitality", "luxury"),
    "民宿": ("hotel", "hospitality", "travel"),
    "餐饮": ("restaurant", "food", "dining"),
    "美食": ("restaurant", "food"),
    "咖啡": ("restaurant", "food", "cafe"),
    "健身": ("fitness", "health", "sport"),
    "运动": ("fitness", "sport"),
    "房产": ("real estate", "property"),
    "地产": ("real estate", "property"),
    "法律": ("legal", "law"),
    "律师": ("legal", "law"),
    "政府": ("government", "public"),
    "政务": ("government", "public"),
    "公益": ("nonprofit", "charity"),
    "非营利": ("nonprofit", "charity"),
    "教育机构": ("education", "school"),
    "艺术": ("art", "creative", "portfolio"),
    "创意": ("creative", "agency", "art"),
    "设计": ("design", "creative"),
    "摄影": ("photography", "portfolio", "visual"),
    "作品集": ("portfolio", "personal"),
    "个人": ("personal", "portfolio"),
    "博客": ("blog", "editorial", "content"),
    "文档": ("documentation", "docs", "technical"),
    "开发工具": ("developer", "devtool", "technical"),
    "代码": ("developer", "code", "technical"),
    "SaaS": ("saas",),
    "企业": ("enterprise", "b2b", "corporate"),
    "公司": ("corporate", "business", "enterprise"),
    "品牌": ("brand", "agency", "luxury"),
    "营销": ("marketing", "conversion", "agency"),
    "广告": ("marketing", "advertising", "agency"),
    "极简": ("minimal", "minimalism", "swiss"),
    "简约": ("minimal", "minimalism", "clean"),
    "深色": ("dark", "dark mode"),
    "暗色": ("dark", "dark mode"),
    "夜间": ("dark", "dark mode"),
    "黑色": ("dark", "dark mode", "black"),
    "浅色": ("light", "clean"),
    "毛玻璃": ("glassmorphism", "glass", "frosted"),
    "玻璃": ("glassmorphism", "glass"),
    "新拟态": ("neumorphism", "soft ui"),
    "粘土": ("claymorphism", "clay"),
    "复古": ("retro", "vintage"),
    "未来": ("futuristic", "cyberpunk", "sci-fi"),
    "赛博": ("cyberpunk", "sci-fi", "neon"),
    "科技": ("tech", "technology", "futuristic"),
    "奢华": ("luxury", "premium", "elegant"),
    "高端": ("luxury", "premium", "elegant"),
    "优雅": ("elegant", "sophisticated"),
    "专业": ("professional", "corporate", "trust"),
    "信任": ("trust", "authority"),
    "活泼": ("playful", "vibrant", "fun"),
    "有趣": ("playful", "fun", "vibrant"),
    "大胆": ("bold", "vibrant", "brutalism"),
    "商务": ("business", "corporate", "b2b"),
    "生产力": ("productivity", "saas", "tool"),
    "工具": ("tool", "utility", "productivity"),
    "笔记": ("notes", "productivity", "personal"),
    "任务": ("task", "productivity", "todo"),
    "日历": ("calendar", "productivity", "schedule"),
    "聊天": ("chat", "messaging", "social"),
    "视频": ("video", "media", "streaming"),
    "音乐": ("music", "audio", "streaming"),
    "播客": ("podcast", "audio", "media"),
    "儿童": ("kids", "children", "playful"),
    "宠物": ("pet", "animal", "friendly"),
    "环保": ("eco", "sustainable", "nature"),
    "自然": ("nature", "organic", "biophilic"),
    "有机": ("organic", "biophilic", "nature"),
    "数据": ("data", "analytics"),
    "报告": ("report", "analytics", "dashboard"),
    "实时": ("realtime", "monitoring"),
    "监控": ("monitoring", "realtime", "observability"),
    "安全": ("security", "trust", "cybersecurity"),
    "开源": ("open source", "developer"),
    "社区论坛": ("community", "forum", "social"),
}
#: 查询分词：中英文标点/空白统一切分
_TOKEN_SPLIT_RE = re.compile(r"[\s,，、;；/|+()（）\[\]{}<>《》\"'“”‘’:：!！?？。.\-_]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "for",
        "with",
        "of",
        "to",
        "in",
        "on",
        "at",
        "by",
        "is",
        "are",
        "be",
        "it",
        "its",
        "my",
        "our",
        "we",
        "you",
        "your",
        "app",
        "application",
        "site",
        "website",
        "page",
        "web",
        "mobile",
        "design",
        "style",
        "system",
        "ui",
        "ux",
        "theme",
        "layout",
    }
)
#: 严重度权重（越小越优先），用于 ux_rules 平局裁决
_SEVERITY_ORDER: dict[str, int] = {"critical": 0, "high": 1, "medium": 2, "low": 3}

# ---------------------------------------------------------------------------
# 内置回退：3 套调色板（数据缺失时使用；每个都满足固定 palette 契约）
# ---------------------------------------------------------------------------
BUILTIN_PALETTES: tuple[dict[str, str], ...] = (
    {
        "name": "enterprise-slate",
        "background": "#F8FAFC",
        "surface": "#FFFFFF",
        "text": "#1E293B",
        "muted": "#475569",
        "primary": "#2563EB",
        "accent": "#EA580C",
        "border": "#E2E8F0",
        "on_primary": "#FFFFFF",
        "on_accent": "#000000",
    },
    {
        "name": "dark-tech",
        "background": "#0B1120",
        "surface": "#111827",
        "text": "#E5E7EB",
        "muted": "#94A3B8",
        "primary": "#3B82F6",
        "accent": "#F59E0B",
        "border": "#1F2937",
        "on_primary": "#FFFFFF",
        "on_accent": "#111827",
    },
    {
        "name": "warm-luxury",
        "background": "#FAF7F2",
        "surface": "#FFFFFF",
        "text": "#2B2118",
        "muted": "#8A7A6D",
        "primary": "#8B5E3C",
        "accent": "#C9A227",
        "border": "#E8DED2",
        "on_primary": "#FFFFFF",
        "on_accent": "#2B2118",
    },
)
#: 内置风格/字体/版式/UX（与真实数据结构同名的字段，保证下游字段一致）
BUILTIN_STYLE: dict[str, str] = {
    "name": "Minimalism & Swiss Style",
    "keywords": "clean, simple, spacious, functional, white space, high contrast, sans-serif, grid-based",
    "best_for": "enterprise apps, dashboards, documentation sites, SaaS platforms",
}
BUILTIN_FONTS: dict[str, str] = {
    "heading": "Inter",
    "body": "Inter",
    "google_fonts_url": "https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap",
}
BUILTIN_LAYOUT: dict[str, str] = {
    "landing_pattern": "Hero + Features + CTA",
    "section_order": "Hero with headline/image > Value prop > Key features (3-5) > CTA section > Footer",
}
BUILTIN_UX_RULES: tuple[dict[str, str], ...] = (
    {
        "issue": "键盘可访问性",
        "severity": "High",
        "do": "所有交互元素可 Tab 聚焦，:focus-visible 有清晰样式",
        "dont": "用 div 当按钮且无键盘支持",
        "category": "Accessibility",
        "platform": "Web",
        "no": "0",
    },
    {
        "issue": "对比度",
        "severity": "High",
        "do": "正文与背景对比度 ≥ 4.5:1，大字号 ≥ 3:1",
        "dont": "浅灰文字放在浅色背景上",
        "category": "Accessibility",
        "platform": "Web",
        "no": "0",
    },
    {
        "issue": "加载反馈",
        "severity": "Medium",
        "do": "异步操作显示 loading / 骨架屏，避免界面假死",
        "dont": "点击后无任何反馈",
        "category": "Feedback",
        "platform": "Web",
        "no": "0",
    },
)
#: 内置版本号（回退结果 version=0）
BUILTIN_VERSION = 0

#: 目录缓存：(解析路径, mtime) -> catalog（同进程内复用；数据更新自动失效）
_CATALOG_CACHE: dict[tuple[str, float], dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# 数据定位 / 加载
# ---------------------------------------------------------------------------
def data_path() -> str:
    """返回实际使用的 index.json 路径（找不到返回空串；供报告/排查）。"""
    resolved = _resolve_data_path()
    return str(resolved) if resolved is not None else ""


def _resolve_data_path() -> Path | None:
    """按 env → profiles glob 的顺序定位 index.json（只看存在性，不解析内容）。"""
    env_value = os.environ.get(DATA_ENV, "").strip()
    if env_value:
        # 显式覆盖优先：env 指向不存在的路径时不回退到 glob（否则无法测试回退/换机排查困难）
        candidate = Path(env_value).expanduser()
        if candidate.is_dir():
            for guess in (candidate / "index.json", candidate / "data" / "index.json"):
                if guess.is_file():
                    return guess
            return None
        if candidate.is_file():
            return candidate
        return None
    profiles_dir = Path.home() / ".dsh" / "profiles"
    matches: list[Path] = []
    if profiles_dir.is_dir():
        for pattern in _PROFILE_GLOBS:
            matches.extend(sorted(profiles_dir.glob(pattern)))
    seen: set[str] = set()
    for item in matches:
        key = str(item)
        if key in seen:
            continue
        seen.add(key)
        if item.is_file():
            return item
    return None


def _load_index(path: Path) -> dict[str, Any] | None:
    """读取并校验 index.json；失败返回 None（不抛异常）。"""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    domains = data.get("domains")
    if not isinstance(domains, dict) or not isinstance(domains.get("style"), list):
        return None
    return data


def _builtin_catalog(reason: str) -> dict[str, Any]:
    """内置回退目录：结构与真实 catalog 一致（但 domains 为空、builtin=True）。"""
    return {
        "ok": True,
        "source": "builtin",
        "path": "",
        "version": BUILTIN_VERSION,
        "generated": "",
        "upstream": "",
        "builtin": True,
        "warning": f"设计数据不可用（{reason}），已回退内置 3 套调色板；结果仅作基线，请检查 DAH_DESIGN_DATA 或 DSH 插件安装。",
        "counts": {
            "style": 1,
            "color": len(BUILTIN_PALETTES),
            "typography": 1,
            "landing": 1,
            "product": 0,
            "ux": len(BUILTIN_UX_RULES),
            "chart": 0,
        },
        "domains": {},
        "styles": [BUILTIN_STYLE],
        "colors": [dict(item) for item in BUILTIN_PALETTES],
        "typography": [BUILTIN_FONTS],
        "landing": [BUILTIN_LAYOUT],
        "ux": [dict(item) for item in BUILTIN_UX_RULES],
        "products": [],
        "charts": [],
        "reasoning": [],
    }


def load_catalog(*, refresh: bool = False) -> dict[str, Any]:
    """加载设计目录（env DAH_DESIGN_DATA 优先，否则 profiles glob）；失败回退内置数据。"""
    env_value = os.environ.get(DATA_ENV, "").strip()
    path = _resolve_data_path()
    if path is None:
        return _builtin_catalog(
            f"{DATA_ENV}={env_value or '<未设置>'}，且未在 ~/.dsh/profiles/*/node_modules/dsh-ui-ux-pro-max/data/index.json 找到数据"
        )
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _builtin_catalog(f"无法读取数据文件状态: {path}")
    cache_key = (str(path), float(mtime))
    cached = _CATALOG_CACHE.get(cache_key)
    if cached is not None and not refresh:
        return cached
    payload = _load_index(path)
    if payload is None:
        return _builtin_catalog(f"index.json 解析失败/结构不符: {path}")
    domains = payload.get("domains") if isinstance(payload.get("domains"), dict) else {}
    styles = [item for item in domains.get("style") or [] if isinstance(item, dict)]
    colors = [item for item in domains.get("color") or [] if isinstance(item, dict)]
    typography = [item for item in domains.get("typography") or [] if isinstance(item, dict)]
    landing = [item for item in domains.get("landing") or [] if isinstance(item, dict)]
    ux = [item for item in domains.get("ux") or [] if isinstance(item, dict)]
    products = [item for item in domains.get("product") or [] if isinstance(item, dict)]
    charts = [item for item in domains.get("chart") or [] if isinstance(item, dict)]
    reasoning = [item for item in payload.get("reasoning") or [] if isinstance(item, dict)]
    catalog = {
        "ok": True,
        "source": str(path),
        "path": str(path),
        "version": int(payload.get("version") or 0),
        "generated": str(payload.get("generated") or ""),
        "upstream": str(payload.get("upstream") or ""),
        "upstream_ref": str(payload.get("upstreamRef") or ""),
        "format": str(payload.get("format") or ""),
        "builtin": False,
        "warning": "",
        "counts": dict(payload.get("counts") or {}),
        "domains": dict(domains),
        "styles": styles[:_MAX_CANDIDATES],
        "colors": colors[:_MAX_CANDIDATES],
        "typography": typography[:_MAX_CANDIDATES],
        "landing": landing[:_MAX_CANDIDATES],
        "ux": ux[:_MAX_CANDIDATES],
        "products": products[:_MAX_CANDIDATES],
        "charts": charts[:_MAX_CANDIDATES],
        "reasoning": reasoning[:_MAX_CANDIDATES],
    }
    _CATALOG_CACHE[cache_key] = catalog
    return catalog


def clear_cache() -> None:
    """清空目录缓存（测试/换数据后用）。"""
    _CATALOG_CACHE.clear()


# ---------------------------------------------------------------------------
# 查询分词：中文 → 英文术语映射 + 英文 token
# ---------------------------------------------------------------------------
def query_tokens(query: Any, product_type: str = "", style: str = "", platform: str = "") -> list[str]:
    """把查询（中/英）确定性切成英文单词 token 列表（长中文词优先映射）。"""
    raw = " ".join(str(item or "") for item in (query, product_type, style, platform)).lower()
    tokens: list[str] = []
    for chinese, english in sorted(_CHINESE_HINTS.items(), key=lambda kv: (-len(kv[0]), kv[0])):
        if chinese and chinese in raw:
            tokens.extend(english)
            raw = raw.replace(chinese, " ")
    for piece in _TOKEN_SPLIT_RE.split(raw):
        token = piece.strip()
        if len(token) < 2 or token in _STOPWORDS:
            continue
        tokens.append(token)
    unique: list[str] = []
    for token in tokens:
        if token and token not in unique:
            unique.append(token)
    return unique[:24]


def wants_dark(tokens: Iterable[str]) -> bool:
    """查询是否偏好深色（dark/dark mode/夜间 等）。"""
    token_set = set(tokens)
    return bool(token_set & {"dark", "night", "midnight"})


def wants_light(tokens: Iterable[str]) -> bool:
    """查询是否**显式**偏好浅色（light/clean/白底 等）。

    第 51 轮补：原来只有 `wants_dark`，无法区分"用户明确要浅色"和"用户没提深浅"。
    于是把没提的情况当成要浅色去过滤，误伤了数据里的设计意图
    （`Financial Dashboard` 本来该给深色背景，被强行改成 #F0F9FF）。
    """
    token_set = set(tokens)
    return bool(token_set & {"light", "clean", "white"}) and not token_set & {
        "dark", "night", "midnight"
    }


# ---------------------------------------------------------------------------
# 色值工具
# ---------------------------------------------------------------------------
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def normalize_hex(value: Any, *, default: str = "#000000") -> str:
    """把颜色统一成大写 HEX（#RGB → #RRGGBB）；非法值返回 default。"""
    text = str(value or "").strip()
    match = _HEX_RE.match(text)
    if not match:
        return default
    digits = match.group(1).upper()
    if len(digits) == 3:
        digits = "".join(char * 2 for char in digits)
    return f"#{digits}"


def _hex_luminance(color: str) -> float:
    """相对亮度（粗略 sRGB 加权，用于深色/浅色判断）。"""
    digits = normalize_hex(color, default="#808080")[1:]
    try:
        red, green, blue = int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)
    except ValueError:  # pragma: no cover - normalize_hex 已保证格式
        return 0.5
    return (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255.0


# ---------------------------------------------------------------------------
# 打分 / 选择
# ---------------------------------------------------------------------------
def _entry_no(entry: dict[str, Any]) -> int:
    try:
        return int(str(entry.get("No") or 0))
    except (TypeError, ValueError):
        return 0


def _text_of(entry: dict[str, Any], field: str) -> str:
    return str(entry.get(field) or "").lower()


def _score_fields(entry: dict[str, Any], weights: Iterable[tuple[str, float]], tokens: Iterable[str]) -> float:
    """按 (字段, 权重) 计算 token 命中分（确定性）。"""
    token_list = list(tokens)
    score = 0.0
    for field, weight in weights:
        text = _text_of(entry, field)
        if not text:
            continue
        for token in token_list:
            if token and token in text:
                score += weight
    return score


def _pick(
    entries: list[dict[str, Any]],
    score_fn,
) -> tuple[dict[str, Any] | None, float]:
    """取分数最高者；平局按 No 升序（确定性）。"""
    best: dict[str, Any] | None = None
    best_score = float("-inf")
    for entry in entries[:_MAX_CANDIDATES]:
        score = float(score_fn(entry))
        if score > best_score or (score == best_score and best is not None and _entry_no(entry) < _entry_no(best)):
            best = entry
            best_score = score
    return best, (best_score if best is not None else 0.0)


def _reasoning_for(products: list[dict[str, Any]], product: dict[str, Any] | None, reasoning: list[dict[str, Any]]) -> dict[str, Any]:
    """按 UI_Category 找 reasoning 行（product 的产品类型与 reasoning 的 UI_Category 对应）。"""
    if not product or not reasoning:
        return {}
    name = str(product.get("Product Type") or "").strip().lower()
    if not name:
        return {}
    for item in reasoning:
        if str(item.get("UI_Category") or "").strip().lower() == name:
            return item
    for item in reasoning:
        category = str(item.get("UI_Category") or "").strip().lower()
        if category and (name in category or category in name):
            return item
    return {}


def _split_style_names(value: Any) -> list[str]:
    text = str(value or "")
    if not text:
        return []
    parts = re.split(r"[+,，、/|;；]+", text)
    return [part.strip().lower() for part in parts if part.strip()]


def _tokens_from_text(*values: Any) -> list[str]:
    tokens: list[str] = []
    for value in values:
        for piece in _TOKEN_SPLIT_RE.split(str(value or "").lower()):
            token = piece.strip()
            if len(token) >= 3 and token not in _STOPWORDS and token not in tokens:
                tokens.append(token)
    return tokens


# ---------------------------------------------------------------------------
# 选择各域
# ---------------------------------------------------------------------------
def _select_product(catalog: dict[str, Any], tokens: list[str], product_type: str) -> dict[str, Any] | None:
    products = catalog.get("products") or []
    if not products:
        return None
    requested = str(product_type or "").strip().lower()
    requested_tokens = query_tokens(product_type) if requested else []

    def score(entry: dict[str, Any]) -> float:
        name = _text_of(entry, "Product Type")
        value = 0.0
        if requested:
            if requested in name or name in requested:
                value += 12.0
            for token in requested_tokens:
                if token in name:
                    value += 5.0
        for token in tokens:
            if token in name:
                value += 4.0
            if token in _text_of(entry, "Keywords"):
                value += 1.0
        return value

    product, product_score = _pick(products, score)
    if product is not None and product_score <= 0:
        return None
    return product


def _select_style(
    catalog: dict[str, Any],
    tokens: list[str],
    product: dict[str, Any] | None,
    reasoning: dict[str, Any],
    style: str,
    platform: str,
) -> dict[str, Any]:
    styles = catalog.get("styles") or []
    preferred_names = [
        *_split_style_names((product or {}).get("Primary Style Recommendation")),
        *_split_style_names((reasoning or {}).get("Style_Priority")),
    ]
    dark = wants_dark(tokens)
    mobile = "mobile" in str(platform or "").lower()
    style_query = str(style or "").strip().lower()

    def score(entry: dict[str, Any]) -> float:
        value = _score_fields(
            entry,
            (
                ("Keywords", 3.0),
                ("Best For", 2.0),
                ("Style Category", 2.0),
                ("Aliases", 2.5),
                ("AI Prompt Keywords", 1.0),
                ("Type", 0.5),
            ),
            tokens,
        )
        category = _text_of(entry, "Style Category")
        name = str(entry.get("Style Category") or "")
        for preferred in preferred_names:
            if preferred and (preferred in category or category in preferred):
                value += 8.0
        if style_query:
            if style_query in category or category in style_query:
                value += 10.0
            for token in query_tokens(style):
                if token in category:
                    value += 4.0
        if dark and "dark" in category:
            value += 6.0
        if mobile and "mobile" in category:
            value += 4.0
        if not mobile and "mobile" in category:
            value -= 2.0
        return value

    best, best_score = _pick(styles, score)
    if best is None:
        return dict(BUILTIN_STYLE)
    # 「没命中」= 所有加分项都没触发（分数 0 或负）。用 < 0 判会漏掉"恰好 0 分"的垃圾输入：
    # 实测 'asdfghjkl qwerty' 的最佳分数正是 0.0、命中 0 个 token（第 51 轮）。
    # 但用户显式传了 style 时不算未命中（那是明确指定的风格）。
    unmatched = best_score <= 0 and not style_query
    if best_score < 0:
        # 没有任何命中时回到数据第一条（No 最小），保持确定性
        best = min(styles, key=_entry_no)
    result = {
        "name": str(best.get("Style Category") or ""),
        "keywords": str(best.get("Keywords") or ""),
        "best_for": str(best.get("Best For") or ""),
        "_raw": best,
    }
    if unmatched:
        # 明确告知：这条建议不是"匹配出来的"，只是数据第一条（避免模型当它是有依据的推荐）
        result["_unmatched"] = True
    return result


def _select_palette_entry(
    catalog: dict[str, Any],
    tokens: list[str],
    product: dict[str, Any] | None,
    reasoning: dict[str, Any],
) -> dict[str, Any] | None:
    colors = catalog.get("colors") or []
    if not colors:
        return None
    product_name = str((product or {}).get("Product Type") or "").strip().lower()
    mood_tokens = _tokens_from_text((reasoning or {}).get("Color_Mood"), (product or {}).get("Color Palette Focus"))
    dark = wants_dark(tokens)

    # 深色/浅色是**用户明确要求**时才当硬约束（第 51 轮修）：
    # 原来只给 +6/-2 分，被 product_type 的 +16 压掉 → 「SaaS 数据看板 深色」返回亮色板。
    # 但也不能反着错：用户**没提**深浅色时不许强行过滤，否则会误伤数据里的设计意图
    # （`Financial Dashboard` 本该给深色背景，被强行改成 #F0F9FF）。
    dark_requested = wants_dark(tokens)
    light_requested = wants_light(tokens)
    dark_note = ""
    pool = colors
    if dark_requested:
        dark_pool = [item for item in colors if _hex_luminance(str(item.get("Background") or "")) < 0.35]
        if dark_pool:
            pool = dark_pool
        else:
            dark_note = "数据里没有深色背景的色板，只能给亮色（已标注）"
    elif light_requested:
        light_pool = [item for item in colors if _hex_luminance(str(item.get("Background") or "")) >= 0.35]
        if light_pool:
            pool = light_pool
    dark = dark_requested

    def score(entry: dict[str, Any]) -> float:
        name = _text_of(entry, "Product Type")
        value = 0.0
        if product_name:
            if name and (name == product_name or name in product_name or product_name in name):
                value += 16.0
        for token in [*tokens, *mood_tokens]:
            if token and token in name:
                value += 5.0
            if token and token in _text_of(entry, "Notes"):
                value += 1.0
        background = str(entry.get("Background") or "")
        luminance = _hex_luminance(background)
        if dark:
            value += 6.0 if luminance < 0.35 else -2.0
        else:
            value += 2.0 if luminance >= 0.35 else -1.0
        return value

    best, best_score = _pick(pool, score)
    if best is None or best_score <= 0:
        return None
    if dark_note:
        best = dict(best)
        best["_note"] = dark_note
    return best


def _select_typography(catalog: dict[str, Any], tokens: list[str], style: dict[str, Any], reasoning: dict[str, Any]) -> dict[str, Any]:
    typography = catalog.get("typography") or []
    mood_tokens = _tokens_from_text((reasoning or {}).get("Typography_Mood"), style.get("keywords"))
    combined = [*tokens, *mood_tokens]
    if not typography:
        return dict(BUILTIN_FONTS)

    def score(entry: dict[str, Any]) -> float:
        value = _score_fields(
            entry,
            (
                ("Mood/Style Keywords", 2.5),
                ("Best For", 2.0),
                ("Font Pairing Name", 1.0),
                ("Category", 1.0),
            ),
            combined,
        )
        # 风格关键词里出现 serif/sans 时优先匹配同类字体搭配
        category = _text_of(entry, "Category")
        style_keywords = str(style.get("keywords") or "").lower()
        if "serif" in style_keywords and "serif" in category:
            value += 2.0
        if "sans" in style_keywords and "sans" in category:
            value += 1.0
        return value

    best, best_score = _pick(typography, score)
    if best is None or best_score <= 0:
        best = min(typography, key=_entry_no)
    return {
        "heading": str(best.get("Heading Font") or ""),
        "body": str(best.get("Body Font") or ""),
        "google_fonts_url": str(best.get("Google Fonts URL") or ""),
        "_category": str(best.get("Category") or ""),
    }


def _select_landing(
    catalog: dict[str, Any],
    tokens: list[str],
    product: dict[str, Any] | None,
    reasoning: dict[str, Any],
    style: dict[str, Any],
) -> dict[str, Any]:
    landing = catalog.get("landing") or []
    if not landing:
        return dict(BUILTIN_LAYOUT)
    preferred = [
        str((product or {}).get("Landing Page Pattern") or "").strip().lower(),
        str((reasoning or {}).get("Recommended_Pattern") or "").strip().lower(),
    ]
    preferred = [item for item in preferred if item]
    style_tokens = _tokens_from_text(style.get("keywords"))

    def score(entry: dict[str, Any]) -> float:
        value = _score_fields(
            entry,
            (
                ("Keywords", 2.5),
                ("Pattern Name", 2.0),
                ("Section Order", 1.0),
                ("Conversion Optimization", 1.0),
            ),
            [*tokens, *style_tokens],
        )
        name = _text_of(entry, "Pattern Name")
        for item in preferred:
            if item and (item in name or name in item):
                value += 10.0
        return value

    best, best_score = _pick(landing, score)
    if best is None or best_score <= 0:
        best = min(landing, key=_entry_no)
    return {
        "landing_pattern": str(best.get("Pattern Name") or ""),
        "section_order": str(best.get("Section Order") or ""),
        "_raw": best,
    }


def _select_ux(
    catalog: dict[str, Any],
    tokens: list[str],
    platform: str,
    *,
    limit: int = UX_RULE_COUNT,
) -> list[dict[str, Any]]:
    ux = catalog.get("ux") or []
    if not ux:
        return [dict(item) for item in BUILTIN_UX_RULES[:limit]]
    platform_text = str(platform or "web").strip().lower()

    def rank_key(entry: dict[str, Any]) -> tuple[float, int, int]:
        value = _score_fields(
            entry,
            (
                ("Issue", 2.5),
                ("Description", 2.0),
                ("Category", 2.0),
                ("Keywords", 2.0),
                ("Do", 1.0),
                ("Don't", 0.5),
            ),
            tokens,
        )
        entry_platform = _text_of(entry, "Platform")
        if platform_text in ("web", "mobile"):
            if "web" in entry_platform and platform_text == "web":
                value += 2.0
            if any(word in entry_platform for word in ("android", "ios", "mobile", "react native")) and platform_text == "mobile":
                value += 2.0
        severity = _SEVERITY_ORDER.get(_text_of(entry, "Severity").strip().lower(), 9)
        return (-value, severity, _entry_no(entry))

    ordered = sorted(ux, key=rank_key)
    if not ordered:
        return [dict(item) for item in BUILTIN_UX_RULES[:limit]]
    selected = ordered[: max(1, min(limit, len(ordered)))]
    rules: list[dict[str, Any]] = []
    for entry in selected:
        rules.append(
            {
                "issue": str(entry.get("Issue") or ""),
                "severity": str(entry.get("Severity") or ""),
                "do": str(entry.get("Do") or ""),
                "dont": str(entry.get("Don't") or ""),
                "category": str(entry.get("Category") or ""),
                "platform": str(entry.get("Platform") or ""),
                "no": str(entry.get("No") or ""),
            }
        )
    return rules


# ---------------------------------------------------------------------------
# tokens / 契约组装
# ---------------------------------------------------------------------------
_VAR_RE = re.compile(r"--([a-z-]+)\s*:\s*([^,;]+)")


def _style_variables(style_entry: dict[str, Any] | None) -> dict[str, str]:
    """解析风格数据的 ``Design System Variables``（形如 "--spacing: 2rem, --border-radius: 0px"）。"""
    if not style_entry:
        return {}
    raw = str(style_entry.get("Design System Variables") or "")
    parsed: dict[str, str] = {}
    for match in _VAR_RE.finditer(raw):
        key = match.group(1).strip()
        value = match.group(2).strip()
        if key and value:
            parsed[key] = value
    return parsed


def build_tokens(style_entry: dict[str, Any] | None, fonts: dict[str, Any]) -> dict[str, str]:
    """生成设计令牌（固定 TOKEN_KEYS；数据缺字段用 _TOKEN_DEFAULTS）。"""
    variables = _style_variables(style_entry)
    tokens = {
        "spacing": variables.get("spacing", _TOKEN_DEFAULTS["spacing"]),
        "radius": variables.get("border-radius", _TOKEN_DEFAULTS["radius"]),
        "shadow": variables.get("shadow", _TOKEN_DEFAULTS["shadow"]),
        "font_weight": variables.get("font-weight", _TOKEN_DEFAULTS["font_weight"]),
        "font_heading": str(fonts.get("heading") or BUILTIN_FONTS["heading"]),
        "font_body": str(fonts.get("body") or BUILTIN_FONTS["body"]),
        "max_width": DEFAULT_MAX_WIDTH,
    }
    return {key: tokens[key] for key in TOKEN_KEYS}


def _palette_from_entry(entry: dict[str, Any] | None, *, dark: bool = False) -> dict[str, str]:
    """把 color 数据项映射成固定 palette 契约（大写 HEX）。"""
    if entry is None:
        palette = dict(BUILTIN_PALETTES[1] if dark else BUILTIN_PALETTES[0])
    else:
        palette = {
            "background": normalize_hex(entry.get("Background")),
            "surface": normalize_hex(entry.get("Card")),
            "text": normalize_hex(entry.get("Foreground")),
            "muted": normalize_hex(entry.get("Muted Foreground")),
            "primary": normalize_hex(entry.get("Primary")),
            "accent": normalize_hex(entry.get("Accent")),
            "border": normalize_hex(entry.get("Border")),
            "on_primary": normalize_hex(entry.get("On Primary")),
            "on_accent": normalize_hex(entry.get("On Accent")),
        }
    return {key: palette[key] for key in PALETTE_KEYS}


def _builtin_palette_for(tokens: list[str]) -> dict[str, str]:
    """内置 3 套调色板的确定性选择：深色关键词 → dark；奢华/优雅 → luxury；否则 enterprise。"""
    token_set = set(tokens)
    if wants_dark(tokens) or "dark" in token_set:
        chosen = BUILTIN_PALETTES[1]
    elif token_set & {"luxury", "premium", "elegant", "warm", "spa", "wellness", "hotel"}:
        chosen = BUILTIN_PALETTES[2]
    else:
        chosen = BUILTIN_PALETTES[0]
    return {key: chosen[key] for key in PALETTE_KEYS}


def _font_stack(name: str, category: str) -> str:
    """字体族回退栈：serif 类搭配给 serif 回退，其余 sans-serif。"""
    cleaned = str(name or "").strip() or "Inter"
    category_text = str(category or "").lower()
    generic = "serif" if "serif" in category_text and "sans" not in category_text.split("+")[0] else "sans-serif"
    return f'"{cleaned}", {generic}'


def recommend(
    query: str = "",
    *,
    product_type: str = "",
    style: str = "",
    platform: str = "web",
) -> dict[str, Any]:
    """确定性设计推荐：中文/英文查询 → 风格/调色板/字体/版式/UX 规则/令牌。

    返回字段固定（见模块 docstring）；数据缺失时 source="builtin" 并带 warning，绝不抛异常。
    """
    try:
        catalog = load_catalog()
    except Exception as exc:  # noqa: BLE001 - 设计桥不允许抛异常
        catalog = _builtin_catalog(f"加载异常 {type(exc).__name__}: {exc}")
    tokens = query_tokens(query, product_type, style, platform)
    product = _select_product(catalog, tokens, product_type)
    reasoning = _reasoning_for(catalog.get("products") or [], product, catalog.get("reasoning") or [])
    style_pick = _select_style(catalog, tokens, product, reasoning, style, platform)
    style_raw = style_pick.pop("_raw", None)
    unmatched = bool(style_pick.pop("_unmatched", False))
    palette_entry = _select_palette_entry(catalog, tokens, product, reasoning)
    palette_note = str((palette_entry or {}).pop("_note", "") or "")
    dark = wants_dark(tokens)
    palette = _palette_from_entry(palette_entry, dark=dark)
    fonts_pick = _select_typography(catalog, tokens, style_pick, reasoning)
    font_category = str(fonts_pick.pop("_category", "") or "")
    fonts = {
        "heading": str(fonts_pick.get("heading") or BUILTIN_FONTS["heading"]),
        "body": str(fonts_pick.get("body") or BUILTIN_FONTS["body"]),
        "google_fonts_url": str(fonts_pick.get("google_fonts_url") or BUILTIN_FONTS["google_fonts_url"]),
        "heading_stack": _font_stack(str(fonts_pick.get("heading") or ""), font_category),
        "body_stack": _font_stack(str(fonts_pick.get("body") or ""), "sans"),
    }
    layout_pick = _select_landing(catalog, tokens, product, reasoning, style_pick)
    layout_pick.pop("_raw", None)
    ux_rules = _select_ux(catalog, tokens, platform, limit=UX_RULE_COUNT)
    token_map = build_tokens(style_raw, fonts)
    result: dict[str, Any] = {
        "ok": True,
        "source": str(catalog.get("source") or "builtin"),
        "version": int(catalog.get("version") or 0),
        "style": {
            "name": style_pick["name"],
            "keywords": style_pick["keywords"],
            "best_for": style_pick["best_for"],
        },
        "palette": palette,
        "fonts": fonts,
        "layout": {
            "landing_pattern": layout_pick["landing_pattern"],
            "section_order": layout_pick["section_order"],
        },
        "ux_rules": ux_rules,
        "tokens": token_map,
    }
    warnings: list[str] = []
    if catalog.get("builtin"):
        warnings.append(str(catalog.get("warning") or ""))
    if unmatched:
        # 明确告知：这条建议不是"匹配出来的"，只是数据第一条
        warnings.append(
            "没有从查询里识别出产品类型/气质关键词，当前是数据里的默认风格，"
            "建议补充更具体的描述（如「SaaS 数据看板 深色」）"
        )
    if palette_note:
        warnings.append(palette_note)
    warning_text = "；".join(item for item in warnings if item)
    if warning_text:
        result["warning"] = warning_text
    return result


# ---------------------------------------------------------------------------
# CSS 变量 / token bundle
# ---------------------------------------------------------------------------
_CSS_VAR_ORDER: tuple[tuple[str, str], ...] = (
    ("--bg", "background"),
    ("--surface", "surface"),
    ("--text", "text"),
    ("--muted", "muted"),
    ("--primary", "primary"),
    ("--accent", "accent"),
    ("--border", "border"),
    ("--on-primary", "on_primary"),
    ("--on-accent", "on_accent"),
)


def css_vars(system: Any) -> str:
    """把 recommend() 结果渲染成 `:root { --bg: ...; }`（传查询字符串=先推荐再渲染）。"""
    if isinstance(system, str):
        system = recommend(system)
    if not isinstance(system, dict):
        system = recommend("")
    palette = system.get("palette") if isinstance(system.get("palette"), dict) else {}
    fonts = system.get("fonts") if isinstance(system.get("fonts"), dict) else {}
    tokens = system.get("tokens") if isinstance(system.get("tokens"), dict) else {}
    lines = [":root {"]
    for css_name, key in _CSS_VAR_ORDER:
        lines.append(f"  {css_name}: {normalize_hex(palette.get(key), default='#000000')};")
    lines.append(f"  --radius: {str(tokens.get('radius') or _TOKEN_DEFAULTS['radius'])};")
    lines.append(f"  --spacing: {str(tokens.get('spacing') or _TOKEN_DEFAULTS['spacing'])};")
    lines.append(f"  --shadow: {str(tokens.get('shadow') or _TOKEN_DEFAULTS['shadow'])};")
    lines.append(f"  --font-weight: {str(tokens.get('font_weight') or _TOKEN_DEFAULTS['font_weight'])};")
    lines.append(f"  --font-heading: {str(fonts.get('heading_stack') or _font_stack(str(fonts.get('heading') or ''), ''))};")
    lines.append(f"  --font-body: {str(fonts.get('body_stack') or _font_stack(str(fonts.get('body') or ''), 'sans'))};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def token_bundle(query: str = "", *, product_type: str = "", style: str = "", platform: str = "web") -> dict[str, Any]:
    """薄封装：recommend + css_vars，一次拿齐设计令牌（exec-gen/CLI 用）。"""
    system = recommend(query, product_type=product_type, style=style, platform=platform)
    return {
        "ok": bool(system.get("ok")),
        "source": system.get("source"),
        "version": system.get("version"),
        "style": system.get("style"),
        "palette": system.get("palette"),
        "fonts": system.get("fonts"),
        "layout": system.get("layout"),
        "tokens": system.get("tokens"),
        "ux_rules": system.get("ux_rules"),
        "css": css_vars(system),
        "warning": system.get("warning", ""),
    }


__all__ = [
    "BUILTIN_FONTS",
    "BUILTIN_LAYOUT",
    "BUILTIN_PALETTES",
    "BUILTIN_STYLE",
    "BUILTIN_UX_RULES",
    "DATA_ENV",
    "DEFAULT_MAX_WIDTH",
    "PALETTE_KEYS",
    "TOKEN_KEYS",
    "UX_RULE_COUNT",
    "build_tokens",
    "clear_cache",
    "css_vars",
    "data_path",
    "load_catalog",
    "normalize_hex",
    "query_tokens",
    "recommend",
    "token_bundle",
    "wants_dark",
]
