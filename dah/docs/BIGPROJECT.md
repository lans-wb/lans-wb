# 大项目能力（`dah/bigproject`）

> 用户诉求原话：*"我需要大项目能力……大项目要有交付能力，速度要快。"*
> 大项目不是"一次生成更多代码"，而是四个硬问题：**能扛规模、断了能续、改了知道影响、重构不靠手抖**。
> 这四件事都由确定性程序完成，`dah big ...` 可直接用，也被 `dah run` 与 MCP 工具复用。

## 1. 四个硬问题 → 四个模块

| 问题 | 模块 | 能力 |
|---|---|---|
| 项目跑到一半崩了/门禁失败，是否从头再来？ | `state.ProjectStateStore` | `.dah/state.json` 状态机：阶段/里程碑/尝试次数/历史；`resume_plan()` 给断点；`check_drift()` 检测 spec/plan/文件漂移；JSON 损坏自动 `.bad` 备份重建 |
| 改一个文件会炸哪里？ | `impact.impact` | AST 符号索引 + 反向依赖：受影响文件/符号/测试、入口可达性、循环依赖、建议任务；120 文件 **127ms** |
| 12 个模块的项目怎么排期验收？ | `scale.*` | 模块依赖图/关键路径/并行宽度；`plan_milestones` 把任务 DAG 切成里程碑；`estimate_project` 估规模；`validate_scale` 查"每文件单 owner/有测试/入口可达/无孤儿" |
| 跨文件重命名/移动模块怎么保证不炸？ | `refactor.rename_symbol` / `move_module` | AST 改写定义+引用+`from ... import`+alias；`dry_run` 先出清单；歧义/冲突拒做；journal 落盘可回滚；改后 `compileall` 校验 |
| 证明"真能扛大项目" | `stress.*` | 确定性合成 SPEC：4/8/12 模块（12 模块 = 77 文件 / 77 任务 / 4 层 / 并行宽度 27 / compileall 通过） |

## 2. 断点续传（`dah run --resume`）

```
dah run --spec SPEC.md --workspace W            # 第一次：init→contract→plan→L1..L4
# 若 L3 门禁失败：状态落盘 phase=repair, milestones[3]=failed, next_action=修复后 --resume
dah run --spec SPEC.md --workspace W --resume   # 只重做 L3/L4，L1/L2 从 state 恢复
```

- 已交付项目再 `--resume`：**0.009s 直接返回既有结果**（读 `.dah/status.json`，不重复执行）；
- spec/plan 漂移（重新冻结/改计划）→ 拒绝续传并说明原因，避免"拿旧计划跑新需求"；
- 工作区文件有改动 → 允许按修复流程续跑，但提示先跑影响面；
- 失败恢复实测：全量 10.4s → 续传 3.8s（只重做 2 层）。

## 3. 影响面示例

```powershell
dah big impact --workspace data\projects\task-cli --changed task_cli/store.py
```

输出：`affected_files` / `affected_symbols`（含 `referenced_by`）/ `affected_tests` /
`entry_reachable` / `cycles` / `suggested_tasks`（TaskCard 兼容 dict，可直接交给 runner）。
门禁失败时 `dah run` 会自动落盘 `.dah/impact_L<seq>.json` 并写进 next_actions。

## 4. 规模规划 / 压测

```powershell
dah big plan  --spec data\demo\synth12_SPEC.md     # module_graph + milestones + estimate + validate
dah big stress --modules 12 --kind crud-cli        # 合成 12 模块项目：parse→plan→validate→generate→compileall
python -m dah.bigproject.stress -n 12              # 等价命令行
```

实测（本机，2026-11-18）：

| 规模 | 任务 | 层数 | 文件 | 并行宽度 | plan+validate+generate |
|---|---|---|---|---|---|
| 4 模块 | 29 | 4 | 29 | 11 | 4.49ms |
| 8 模块 | 53 | 4 | 53 | 19 | 4.85ms |
| 12 模块 | 77 | 4 | 77 | 27 | 6.92ms |

`dah bench --suite bigproject`：8 模块全链 P95 **3.9ms**，`validate_scale` 0 问题。

## 5. 状态机语义

- 阶段：`init → contract → plan → execute → gate → (repair) → done | failed`；非法迁移直接报错（不静默）。
- 里程碑记录：`record_milestone(seq, passed|failed, failed_checks, attribution, report_path)`；
  上游恢复后下游可重跑（guard 侧同样支持）。
- 历史最多 200 条，写盘全部走 `dah.util` 原子写（tmp + `os.replace`）。
- `snapshot_files()` 只对 `.py` 建哈希基线（忽略 `.dah/`、`data/`、缓存），供下一次漂移检测。

## 6. 边界（诚实声明）

- **生成器当前是"单实体模板"**：一个 SPEC 描述一个实体/一张表；12 模块压测验证的是
  **规划/门禁/续传/影响面/重构在规模上的正确性**，不是"12 个不同业务域自动生成"。
  多业务域需要多个 SPEC/多次交付（或后续做多蓝图组合）。
- 影响面是 AST 静态近似（import/名字引用），动态调用（getattr/字符串反射）不在覆盖内。
- `rename_symbol` 拒绝歧义（多处定义/局部变量同名/参数同名），不猜；`move_module` 同。
- cleanroom 是最终硬门禁：任何"看起来完成"都必须再过一次性干净环境。
