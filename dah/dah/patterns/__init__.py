"""确定性代码/项目生成器（OWNED BY teammate: execution）。

子模块：
- blueprint.py: 从需求文本解析 Blueprint（结构化章节 + 可选 fenced json 蓝图块）
- templates.py: 预验证的代码模板（CRUD store / CLI / models / report / tests / README / run.bat）
- generator.py : 按 TaskCard 生成 {path: content}；generate_all(bp) 生成全套文件

接口：
    parse_blueprint(requirement: str) -> Blueprint
    validate_blueprint(bp: Blueprint) -> list[str]
    generate_all(bp: Blueprint) -> dict[str, str]
    generate(task: TaskCard, bp: Blueprint) -> dict[str, str]
    catalog() -> list[dict]          # 能力目录（kind/roles/storage），用于能力边界查询

硬性要求：
1. 生成的 Python 必须是真实可运行实现（不是 TODO 占位）；支持 storage=json 与 csv；其余 storage 明确报不支持；
2. 支持 kind="crud-cli"（增删改查 + 可选 search/sum/report）与 kind="data-report"（CSV 分组聚合）；
3. 生成 tests/（pytest，覆盖 add/list/get/update/delete/search/sum/CLI 退出码），README.md，run.bat；
4. 生成文件必须与 Blueprint.modules / CLI.commands 对应；契约里声明的公开符号必须真实存在（AST 校验通过）；
5. 同一 Blueprint 生成结果确定（内容不含时间戳/随机数）；
6. 代码风格：from __future__ import annotations、标准库、utf-8。
"""

from __future__ import annotations

from .blueprint import parse_blueprint, validate_blueprint
from .generator import catalog, generate, generate_all

__all__ = ["parse_blueprint", "validate_blueprint", "generate_all", "generate", "catalog"]
