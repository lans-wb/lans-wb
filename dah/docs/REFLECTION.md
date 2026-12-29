# 反思学习（Reflection）：失败 → 修复 → 经验 → 自动检查项 → 复用

> 目标：项目跑失败、修好之后，把「这次到底是什么问题、实际怎么修的、下次怎么提前发现」
> 沉淀成**结构化经验**；下次同类项目自动带检查项，并用 `hits` 计数度量复用价值。
> 全部确定性（纯 Python + SQLite + re），**不调用任何 LLM**，不靠模型自夸「我学会了」。

代码：`dah/reflection.py`；测试：`tests/test_reflection.py`；默认库：`data/lessons.db`。

---

## 1. 闭环

```text
门禁失败 ──► diagnose/guard 给出 error_text + diagnosis
              │
              ▼
        fix_actions（真实执行过的修复动作） + files_changed + gate_passed
              │
              ▼
        extract_lesson(...)              # 只从真实证据构造 Lesson
              │   signature 归一化：去时间/路径/行号/内存地址/数字
              ▼
        LessonStore.record(lesson)       # SQLite 落盘；同 signature → hits+1
              │
              ▼
        LessonStore.recall(task_type, error_classes, role)   # 下次同类项目召回
              │
              ▼
        probes_from_lessons → run_probes(workspace)          # 确定性自动体检
              │
              ▼
        findings(file/line/message) ──► 证据 / next_actions / 门禁前 warning
```

关键点：**fix 只能来自实际执行的动作**。没有 `fix_actions` 时 `fix` 保持空串，不编造；
没有 `error_text/diagnosis` 时返回带 `insufficient_evidence=True` 的 Lesson（不会被 record 沉淀）。

---

## 2. 数据表（SQLite，`data/lessons.db`）

```sql
CREATE TABLE lessons (
    id TEXT PRIMARY KEY,             -- les_<stable_hash(task_type, error_class, signature)>
    task_type TEXT,                  -- build_project / write_source / ...
    error_class TEXT,                -- import_error / test_failure / missing_file / timeout / ...
    signature TEXT UNIQUE,           -- 归一化错误签名（去重键）
    root_cause TEXT,                 -- 来自 diagnosis.detail / candidates / 错误首行
    fix TEXT,                        -- 修复摘要（只描述实际动作）
    fix_actions TEXT,                -- JSON 数组：实际执行过的修复动作
    applicability TEXT,              -- JSON：{role, files_changed, gate_passed, error_class, has_fix_actions}
    probe TEXT,                      -- JSON：确定性检查项（可为空 {}）
    project_key TEXT,
    created_ts TEXT, last_seen_ts TEXT,
    hits INTEGER DEFAULT 1,          -- 复用次数（同类失败再次出现 → +1）
    status TEXT DEFAULT 'active'     -- active | deprecated（govern 生命周期）
);
-- 唯一索引 signature；task_type/status 普通索引
```

签名归一化示例（同一个错误、不同环境 → 同 signature → hits 累加）：

```text
FileNotFoundError: [Errno 2] No such file: '<work-root>\proj_a\main.py' line 42 addr 0x7ffd1234
FileNotFoundError: [Errno 2] No such file: '<tmp-root>\proj_b\main.py'   line 7  addr 0xdeadbeef
  → file not found: <n> no such file: <path> line <n> addr <addr>
```

---

## 3. 一条真实经验（JSON 样例）

由 `extract_lesson(error_text=..., diagnosis=..., fix_actions=..., files_changed=..., gate_passed=True, project_key="proj_demo")`
真实生成并 `record`：

```json
{
  "id": "les_329334d386d5",
  "task_type": "build_project",
  "error_class": "import_error",
  "signature": "modulenotfounderror: no module named 'requests' no module named 'requests'(<path>:<n>) ev1: modulenotfounderror: no module named 'requests'",
  "root_cause": "No module named 'requests'(<work-root>\\proj\\store.py:3)",
  "fix": "实际执行 1 个修复动作：重写 store.py:移除 requests,改用 urllib.request；涉及文件：store.py；修复后门禁通过",
  "fix_actions": ["重写 store.py:移除 requests,改用 urllib.request"],
  "applicability": {
    "role": "store",
    "files_changed": ["store.py"],
    "gate_passed": true,
    "error_class": "import_error",
    "has_fix_actions": true
  },
  "probe": {
    "name": "forbid_import_requests",
    "glob": "**/*.py",
    "pattern": "(?m)^\\s*(?:import|from)\\s+requests\\b",
    "mode": "absent",
    "message": "上次失败：缺少第三方模块 requests；下次交付前检查不应再依赖它"
  },
  "project_key": "proj_demo",
  "hits": 1,
  "status": "active",
  "created_ts": "2026-11-18T22:37:50",
  "last_seen_ts": "2026-11-18T22:37:50"
}
```

同类失败第二次出现（命中同一 signature）后：`hits = 2`，`last_seen_ts` 更新，行数不增加。

---

## 4. 对外 API（Lead 接线用，签名冻结）

```python
extract_lesson(
    *,
    error_text: str = "",
    diagnosis=None,                      # dah.schemas.Diagnosis 对象或 dict
    fix_actions: Sequence[str] = (),     # 实际执行过的修复动作（禁止编造）
    files_changed: Sequence[str] = (),   # 实际改动/重生成的文件（推断 role + 自动 probe）
    gate_passed: bool = True,
    project_key: str = "",
    task_type: str = "build_project",
) -> Lesson                              # 异常安全：坏参数不抛

class LessonStore:                       # path=None → data/lessons.db（测试务必传 tmp 路径）
    def __init__(self, path=None)
    def record(self, lesson) -> str      # 去重：同 signature → hits+1；坏参数/空签名返回 ""
    def recall(self, task_type="", error_classes=(), role="", limit=5) -> list[Lesson]
    def stats(self) -> dict
    def govern(self, *, min_age_days=30, max_hits=0) -> dict
    def close(self) -> None              # 幂等

probes_from_lessons(lessons) -> list[dict]
run_probes(workspace, lessons=None) -> {"checked": int, "findings": [...], "hits": int}
```

`recall` 打分：同类 `task_type` +2 / 错误类 `error_class` +2 / `applicability.role` +1；
按 `hits` 降序、`id` 升序稳定排序；给了任一过滤条件时只返回 score>0 的条目。
`findings` 每项固定为 `{lesson_id, name, file, line, message}`（`file` 为相对 workspace 的 posix 路径）。

---

## 5. probe：确定性检查项

Lesson 可附带一个 probe（也由 `extract_lesson` 在证据充分时自动推导）：

```json
{"name": "forbid_import_requests",
 "glob": "**/*.py",
 "pattern": "(?m)^\\s*(?:import|from)\\s+requests\\b",
 "mode": "absent",
 "message": "不该再依赖 requests"}
```

语义（只读：`pathlib.Path.glob` + `re`，**不执行任何代码**）：

| mode | pattern | 检查逻辑 | 产出 finding 的条件 |
|---|---|---|---|
| `absent` | 正则 | 在 glob 匹配的文件内容里找 pattern | 找到 ≥1 处 → 每处一条 finding（file/line） |
| `present` | 正则 | 在所有 glob 文件里找 pattern | 一处都没找到 → 一条 finding（file=""、line=0） |
| `absent` | `null` | 只查文件存在性 | glob 匹配到文件 → 每条文件一条 finding |
| `present` | `null` | 只查文件存在性 | glob 一个文件都没匹配到 → 一条 finding |

自动推导（`extract_lesson` 内部，证据不足时不生成）：
- `No module named 'X'` 且 X **不属于项目自身包** → `forbid_import_X`（absent，扫 `**/*.py`）；
- 自身包 + 嵌套重复（`No module named 'pkg.sub.sub'`）→ `nested_relative_import_<sub>`（见 §5.1 误报防护）；
- `missing_file` → `file_exists_<name>`（present，pattern=null）；
- `test_failure` → `tests_present`（present，要求 `tests/**/*.py` 里有 `def test_`）；
- 缺少 README 类错误 → `readme_present`。

### 5.1 probe 误报防护（自身包 / 精确模式）

真实回放教训（data/projects/synth12 的 L3 失败）：项目自己的包 `synth12` 内层代码误写成
`from .mod_01.models import ...`（在 `synth12/mod_01/service.py` 里），实际报错
`No module named 'synth12.mod_01.mod_01'`。**旧逻辑**只看到「缺失模块」就生成：

```json
{"name": "forbid_import_synth12", "glob": "**/*.py",
 "pattern": "(?m)^\\s*(?:import|from)\\s+synth12\\b", "mode": "absent",
 "message": "上次失败：缺少第三方模块 synth12；下次交付前检查不应再依赖它"}
```

但 `synth12` 正是项目自身包：新工程里合法的 `from synth12.mod_01.models import X` 会被判为
100% 误报（旧 probe 在该文件命中 1 次），而真正出错的相对导入文件旧 probe 命中 0 次
（既误报又没用）。**修复后**：

```json
{"name": "nested_relative_import_mod_01", "glob": "**/*.py",
 "pattern": "(?m)^\\s*from\\s+\\.mod_[0-9]+\\b", "mode": "absent",
 "message": "上次失败：嵌套包内用 `from .mod_01` 会解析到错误路径 synth12.mod_01.mod_01；改用绝对导入 `from synth12.mod_01.xxx import ...` 或包内相对导入 `from .xxx import ...`"}
```

两条防护规则：

1. **自身包守卫**：从 `files_changed` + `diagnosis.candidates` + 证据链/错误文本里的**相对 .py 路径**
   推断项目包根（`synth12/mod_01/a.py → synth12`；`src/pkg/a.py → pkg`）。
   缺失模块的首段（或前两段）等于包根 → **绝不**生成 `forbid_import_<自身包>`；
   宁可 `probe=None`，也不产生假检查。
2. **嵌套相对导入精确规则**：仅当错误形如 `<pkg>.<sub>.<sub>`（包名重复）**且**有证据显示
   文件位于 `<pkg>/<sub>/` 下 → 生成最小相对导入模式：
   - 子包名带数字后缀（`mod_01`）→ `from .mod_[0-9]+`（覆盖 `mod_02..mod_12` 同族错误，
     不会误伤 `.models` 这种正确相对导入）；
   - 否则 → `from .<sub>` 精确匹配。
   证据不足时返回 `probe=None`；**不使用「禁止所有相对导入」这种过宽规则**。

真实 artifacts 命中对比（同一 Lesson 的 probe 分别执行）：

| 工作区 | 旧 probe（forbid_import_synth12） | 新 probe（nested_relative_import_mod_01） |
|---|---|---|
| 合法绝对导入文件 `from synth12.mod_01.models import X` | **1（误报）** | **0** |
| 旧 bug 文件 `from .mod_01.models import X` | 0 | **1** |
| 真实 `data/projects/synth12`（12 个 service.py） | 0 | **24** |

第三方缺失模块（如 `requests`）的 `forbid_import_requests` 规则保持不变（回归测试锁定）。

`run_probes` 输出示例（新项目里仍 import requests）：

```json
{
  "checked": 1,
  "findings": [
    {"lesson_id": "les_329334d386d5", "name": "forbid_import_requests",
     "file": "store.py", "line": 2,
     "message": "上次失败:缺少第三方模块 requests;下次交付前检查不应再依赖它"}
  ],
  "hits": 1
}
```

---

## 6. 建议接线点（项目 driver）

### 6.1 门禁失败 → 修复成功之后（沉淀经验）

在 `dah/project.py::_gate_with_repair` 的修复循环**成功退出**后（`gate.status == "passed"` 且
`self.result.repairs > 0`）调用；需要在此前保存三个局部变量：初次失败门禁摘要、最后一轮
`diagnosis`/`actions`、`_apply_repairs` 实际改写的文件列表：

```python
from .reflection import LessonStore, extract_lesson

lesson = extract_lesson(
    error_text=str(getattr(first_failure, "detail", "") or "") or "\n".join(first_failure.failed_checks),
    diagnosis=last_diagnosis,          # Diagnosis 对象或 to_dict() 均可
    fix_actions=list(last_actions),    # repair_actions(diagnosis) 实际执行过的动作
    files_changed=list(last_applied_files),  # _apply_repairs 真正重写/生成的文件
    gate_passed=True,                  # 仅修复成功才沉淀
    project_key=self.state.project_key or self.spec.project_key,
    task_type="build_project",
)
store = LessonStore()                  # 或注入 self._lesson_store 复用连接
try:
    lesson_id = store.record(lesson)
finally:
    store.close()
self.reporter(f"reflection: 已沉淀经验 {lesson_id}（hits 复用计数 +1）")
```

最小改动提示：`_gate_with_repair` 开头存 `first_failure = gate`；循环内保留
`last_diagnosis, last_actions`；`_apply_repairs` 把 `target_files`/实际执行成功的文件返回给调用方
（当前只返回 bool），即可满足参数来源。

### 6.2 新项目 plan 之后 / 门禁之前（自动带检查项）

```python
from .reflection import LessonStore, run_probes

store = LessonStore()
try:
    lessons = store.recall(
        task_type="build_project",
        error_classes=(),              # 可传当前计划风险类，如 ["import_error", "test_failure"]
        role="",                       # 可按角色细化，如 "store"
        limit=5,
    )
finally:
    store.close()

report = run_probes(self.workspace, lessons)   # 只读；lessons=None 时自动从默认库 recall
if report["hits"]:
    for finding in report["findings"]:
        self._add_evidence(
            "history",
            f"reflection.probe.{finding['name']}",
            f"{finding['file']}:{finding['line']} {finding['message']}",
            supports=["repair"],
        )
    self.result.next_actions.append(
        f"反射检查发现 {report['hits']} 个历史风险点（.dah/ 证据已记录，门禁前请先修复）"
    )
```

建议：probe findings **默认不自动阻断**（避免历史经验误伤新项目），先作为证据/warning；
由门禁本身决定是否通过。需要强约束时可在 gate 前把 findings>0 视为失败（策略可配置）。

---

## 7. 生命周期与治理

- `record` 重复命中 → `hits+1`、`last_seen_ts` 更新、`status` 重新置 `active`；
- `govern(min_age_days=30, max_hits=0)`：对「超过 N 天未再命中且 hits ≤ max_hits」的经验标记
  `deprecated`（保留历史、不再被 recall 返回；再次命中会自动重新激活）；
- `stats()` 输出总数/active/deprecated/hits_total/按 task_type、error_class 分组/top 命中；
- 库损坏行（非法 JSON/空签名/坏类型）在读取时跳过，坏参数 `record` 返回 `""`，**不抛异常**。

---

## 8. 边界（明确不做什么）

1. **只沉淀结构化证据**：`error_text` / `diagnosis` / `fix_actions` / `files_changed` / `gate_passed`；
   不接受自由文本当「经验」，不接受模型自述「我学会了」。
2. **不做在线训练 / 不更新模型权重 / 不建向量索引**：SQLite + 确定性打分，可审计、可回滚。
3. **fix 必须来自实际执行动作**：没有动作就留空，不编造修复步骤。
4. **probe 只做确定性 regex**：只读 workspace，不执行代码、不联网、不改文件。
5. **与 `dah/experience.py` 分工**：experience 存 L0 轨迹 / L1 反思 / L2 跨任务规律（任务级）；
   reflection 存「错误签名 → 修复配方 + 检查项」（错误级、可执行），两者互不替代。
6. 默认库 `data/lessons.db` 可用 `LessonStore(path)` 完全覆盖；测试全程使用临时路径，不写真实库。
