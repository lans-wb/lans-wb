# 视觉 QA 与设计系统桥（`dah/bridge/design.py` + `dah/bridge/visual.py`）

> 两个能力都不调用云端、不调用 LLM 做「生成」：
> - **设计系统桥**：直读 DSH 插件 `dsh-ui-ux-pro-max` 的**离线数据库**（纯规则查表/打分）；
> - **视觉 QA**：截图后交给**本机 llama.cpp 多模态端点**（127.0.0.1:8082）做理解，失败如实报错。

---

## 1. 能力边界（先看这里）

| 能力 | 能做 | 不能做 |
|---|---|---|
| 设计系统桥 | 88 风格 / 192 调色板 / 74 字体搭配 / 119 UX 规范 / 34 落地页模式 / 25 图表类型 的确定性检索与排序；输出固定字段契约（style/palette/fonts/layout/ux_rules/tokens）与 `:root{}` CSS 变量 | 不做像素级生成/不调 LLM 自由创作；数据缺失时只能给 3 套内置基线调色板（会标 `source="builtin"`） |
| 视觉 QA | 截图 → 本地 VLM 描述 → 确定性 findings 抽取（issue/layout/text/suggestion/observation） | **没有可用的本地 VLM 时不会编造答案**：返回 `ok=False + error + hint`，`answer=""`、`findings=[]`；不调用任何云端视觉 API |

本机数据/端点定位：

- 设计数据：`~/.dsh/profiles/desktop/node_modules/dsh-ui-ux-pro-max/data/index.json`
  （可用 `DAH_DESIGN_DATA` 覆盖；也可指向其 `data/` 目录）
- 视觉端点：`http://127.0.0.1:8082/v1`（llama.cpp OpenAI 兼容；可用 `PC_VISION_BASE_URL` / `PC_VISION_MODEL` 覆盖，
  由 pc sidecar 读取）
- 截图目录：`data/bridge/screenshots/`；PC 动作审计：`data/bridge/pc-audit.jsonl`

---

## 2. 设计系统桥用法

```python
from dah.bridge import design            # 或 from dah.bridge import design_recommend, token_bundle

system = design.recommend("财务 数据看板 深色", product_type="Financial Dashboard")
# 固定契约字段：
#   style{name,keywords,best_for}
#   palette{background,surface,text,muted,primary,accent,border,on_primary,on_accent}
#   fonts{heading,body,google_fonts_url}          # 额外含 heading_stack/body_stack 方便直接写 CSS
#   layout{landing_pattern,section_order}
#   ux_rules[3]                                    # {issue,severity,do,dont,category,platform,no}
#   tokens{spacing,radius,shadow,font_weight,font_heading,font_body,max_width}
print(design.css_vars(system))                     # :root { --bg: ...; --primary: ...; }
bundle = design.token_bundle("美妆 疗愈 高端")      # recommend + css 的薄封装
print(design.data_path())                          # 实际使用的 index.json 路径（审计用）
```

推荐规则（**确定性**，同输入同输出）：

1. 中文查询先按内置「中文 → 英文术语表」映射（如 `财务→finance/financial`、`数据看板→dashboard/analytics`、
   `深色→dark`），再与英文语料做关键词匹配；
2. 打分 = 字段命中权重和（风格 Keywords > Best For/Aliases > 名称…），平局按数据里的 `No` 升序；
3. 产品类型（`product_type`）命中产品表后，用其 `Primary Style Recommendation` / `Landing Page Pattern` /
   `Color Palette Focus` 与 reasoning 表的 `Typography_Mood` / `Color_Mood` / `Recommended_Pattern` 做加权；
4. 调色板按产品类型精确匹配，深色关键词会优先选深背景；颜色统一规范化为**大写 HEX**；
5. 数据缺失/损坏 → `source="builtin"` + `warning` + 内置 3 套调色板（enterprise-slate / dark-tech / warm-luxury），不抛异常。

### 示例一：财务数据看板（深色）

```json
{
  "ok": true,
  "source": "<user-home>\\.dsh\\profiles\\desktop\\node_modules\\dsh-ui-ux-pro-max\\data\\index.json",
  "version": 1,
  "style": {"name": "Data-Dense Dashboard", "keywords": "...", "best_for": "..."},
  "palette": {
    "background": "#020617", "surface": "#0E1223", "text": "#F8FAFC", "muted": "#94A3B8",
    "primary": "#0F172A", "accent": "#22C55E", "border": "#334155",
    "on_primary": "#FFFFFF", "on_accent": "#0F172A"
  },
  "fonts": {"heading": "Fira Code", "body": "Fira Sans", "google_fonts_url": "https://fonts.googleapis.com/css2?..."},
  "layout": {"landing_pattern": "Bento Grid Showcase", "section_order": "..."},
  "tokens": {"spacing": "1rem", "radius": "8px", "shadow": "...", "font_weight": "400-700",
             "font_heading": "Fira Code", "font_body": "Fira Sans", "max_width": "1200px"}
}
```

### 示例二：美妆/疗愈/高端

```json
{
  "ok": true,
  "style": {"name": "Neumorphism", "...": "..."},
  "palette": {
    "background": "#FDF2F8", "surface": "#FFFFFF", "text": "#831843", "muted": "#475569",
    "primary": "#EC4899", "accent": "#8B5CF6", "border": "#FBCFE8",
    "on_primary": "#000000", "on_accent": "#000000"
  },
  "fonts": {"heading": "Playfair Display", "body": "Inter"},
  "layout": {"landing_pattern": "Hero-Centric Design"},
  "tokens": {"spacing": "1rem", "radius": "14px", "font_heading": "Playfair Display", "font_body": "Inter"}
}
```

> 真实数据里 `palette` 全部来自离线数据库的调色板行，不是内置回退；回退时结果会多一个 `warning` 字段且
> `source="builtin"`。

---

## 3. 设计数据来源与许可

- 插件：`dsh-ui-ux-pro-max` **v1.4.1**，`license: MIT`；
- 上游：`https://github.com/nextlevelbuilder/ui-ux-pro-max-skill`，
  `index.json` 内记录 `upstreamRef=56ea9cf174ed86786187daa9de0e6247cb0747e4`（commit，2026-10-15）、
  `generated=2026-10-18T03:59:34Z`；数据快照 1,496,553 bytes；
- 本仓库**不复制**该数据库，只在其已安装位置只读加载（`dah/bridge/design.py` 不写入该目录）；
- 计数（来自数据文件自身 `counts`）：style 88、color 192、typography 74、landing 34、product 192、ux 119、
  chart 25、icons 105、gsap 17、react 44、web 32、stacks 22 套、googleFonts 1934。
- 数据缺失/换机器：设置 `DAH_DESIGN_DATA` 指向任意 `index.json`（格式 `ui-ux-pro-max-database`）即可；
  显式设置但路径无效时会回退内置基线（不静默使用别的 profile 数据，便于排查）。

---

## 4. 视觉 QA 用法与数据流

```python
from dah.bridge import visual

visual.capture()                                   # 截全屏，落到 data/bridge/screenshots/
visual.capture(region="0,0,800,600")               # 截区域
visual.open_url("http://127.0.0.1:8000/")          # 只允许 http/https
review = visual.ui_review("E:/.../shot.png", "检查首屏布局与可读性", timeout_s=90)
# {ok, answer, findings[{kind,text}], model, elapsed_ms, image_path, question, error, hint}
visual.capture_and_review(region="0,0,1280,800")   # 截图 + 审查一步到位
```

数据流：

```
visual.capture ──> computer.screenshot ──> pc sidecar(screen_screenshot)
visual.ui_review ──> computer.vision_inspect ──> pc sidecar(vision_inspect)
                   ──> llama.cpp OpenAI 兼容端点（默认 http://127.0.0.1:8082/v1）
```

安全与隐私：

- 截图/视觉请求**只在本机**（`PC_VISION_BASE_URL` 默认 127.0.0.1），不调用云端；
- 截图存 `data/bridge/screenshots/`，PC 动作写 `data/bridge/pc-audit.jsonl`（音频/键鼠输入不含明文）；
- `ui_review` 不做任何键盘/鼠标动作，只读屏幕。

---

## 5. 本机 VLM 现状（2026-11-18 实测，如实记录）

- `GET http://127.0.0.1:8082/v1/models` → **200**，模型含 `qwen3.5-9b` / `qwen3.5-9b-fast` / `qwen3.5-4b` 等（按需加载，初始 `unloaded`）；
- 直连 `POST /v1/chat/completions`（带截图 base64，`max_tokens=1024`）→ **可以正确理解截图**（中文描述窗口标题/侧边栏/对话区，
  `finish_reason="length"`，`reasoning_content≈1762` tokens、`content≈119` 字符）；
- 但经 **pc sidecar `vision_inspect`** 时，sidecar 内部固定 `max_tokens=512`，被 `reasoning_content` 全部占用 →
  返回的 `content` 为空 → `visual.ui_review` 会如实返回：

```json
{"ok": false, "answer": "", "findings": [], "error": "VLM 返回空答案（模型未输出 content）",
 "hint": "本地视觉模型不可用或未返回文本：检查 llama-server 8082 是否加载多模态模型（含 mmproj）；可换非 reasoning 模型别名…；禁止伪造视觉结论。"}
```

**已修复（2026-11-18 22:47，Lead）**：`<slm2-root>\sidecar\pc_server\vision.py`
1. `max_tokens` 512 → **2048**（reasoning 之后仍给正文留空间）；
2. 增加 `reasoning_content` 兜底：`content` 为空时用思考文本作为答案，并返回 `answer_source="reasoning_content"`
   （显式标记来源，不伪造成正常 content）；两者都为空才报 `VISION_EMPTY_ANSWER`。
修复后 `visual.ui_review` 无需改动即返回真实视觉结论（见 §9），pc sidecar 33 个测试仍全绿。

历史修复建议（保留作排障参考）：

1. `pc_server/vision.py` 的 `max_tokens` 提到 ≥1536；或解析 `reasoning_content` 作为答案；
2. 换非 reasoning 的视觉模型别名（`PC_VISION_MODEL=qwen3.5-9b-fast` 等）；
3. 确认模型带视觉投影（mmproj），否则图片输入会 400/500。

---

## 6. 失败语义（统一）

所有失败都返回 `ok=False`，并带 `error`（原因）与 `hint`（下一步），不会抛异常、不会返回假答案：

| 场景 | error 示例 | hint 示例 |
|---|---|---|
| pc sidecar 不可用 | `unavailable: pc sidecar 不可用` | 检查 `<slm2-root>\sidecar` / `DAH_SIDECAR_ROOT` |
| 视觉端点不可达 | `视觉端点不可达（VISION_UNAVAILABLE）` | 启动 llama-server 8082 并带 mmproj |
| 模型返回空 content | `VLM 返回空答案（模型未输出 content）` | 见 §5 修复建议 |
| 截图失败 | `截图失败，无法视觉审查：...` | 检查桌面会话/窗口 |
| URL 非 http(s) | `拒绝打开非 http(s) URL` | 只允许 http/https |

---

## 7. 测试

```powershell
cd <repo-root>
<slm2-root>\.venv\Scripts\python.exe -m pytest -o addopts="" tests/test_bridge_design.py tests/test_bridge_visual.py -q
```

- `tests/test_bridge_design.py`（19 条）：真实数据定位/数量、recommend 两例差异、调色板大写 HEX、确定性、
  中文查询映射、CSS 变量、token_bundle、内置回退（env 缺失/坏 JSON）、env 覆盖、缓存；
- `tests/test_bridge_visual.py`（19 条）：capture/open_url 契约、ui_review 成功路径、VLM 不可用/空答案/
  异常时**不伪造**、自动截图、findings 确定性分类、capture_and_review 组合；
- 测试全部 mock `computer.screenshot` / `computer.vision_inspect` / `webbrowser.open`，不触发真实截图或模型调用。

---

## 8. 已知风险

1. **reasoning 模型 + 小 max_tokens** 曾阻塞本机视觉 QA；已于 2026-11-18 修复（max_tokens 2048 + reasoning_content 兜底，见 §5）；换端点/模型时需复核该配置；
2. 设计数据属于第三方插件快照（MIT）；升级插件后 `counts`/字段可能变化，`tests/test_bridge_design.py` 的数量断言会第一时间报警；
3. 设计推荐是规则匹配结果，不等于审美评审；exec-gen 只应把它当**约束基线**（颜色/字体/间距令牌），不要宣称“设计已通过评审”；
4. 截图含屏幕内容，属敏感数据：只存本机 `data/bridge/screenshots/`，不要上传；视觉端点必须保持 localhost。

---

## 9. 真实端到端复审（修复后证据）

### 9.1 本机截图理解（DSH 窗口，2026-11-18 22:47）

`visual.ui_review(image=<repo-root>\data\bridge\screenshots\shot_20261118_215133_0a8a9258.png)` 返回真答案
（非伪造）：识别出窗口标题「deepseek HARESS」、左侧边栏（新会话/插件/自动化任务）、主编辑区日志流、
底部任务卡片、状态栏（Token 用量/缓存命中率），并给出深色模式+蓝色高亮的配色描述。

### 9.2 生成页面视觉评审 → 模板修复 → 复评

| 阶段 | 产物 | 本机多模态结论（摘要） |
|---|---|---|
| 修复前 | `data/demo/ui_demo.png`（Task 管理台 v1） | 数字列左对齐不专业；提示条粉红底+深蓝字语义刺眼；输入框边框/lede 对比度不足；头部层级与 status chip 对齐需调整 |
| 修复后 | `data/demo/ui_demo_fixed.png`（v2） | 数字列/操作列对齐清晰；提示条为蓝色 info 语义；输入框/说明文字对比度足够；顶部层级与右上状态标签对齐 |

对应模板改动（`dah/patterns/templates.py`，确定性）：`.num` 右对齐+tabular-nums、`.alert` info/error
语义分色、`--color-border-strong`/`--color-muted-strong` 对比度变量、masthead flex 对齐；
生成项目 14 文件 / 4 门禁全过 / 16.4s，模板测试 28 条 + 三套 73 条全绿。

> 边界：VLM 评审是**辅助发现问题的工具**，不是审美仲裁；结论要结合真实截图与可复现的模板改动验证。

