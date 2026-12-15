# 数据与恢复规范

## 运行目录

调用 `Workspace.open(path)` 获取路径对象。新建 MCP 或技能包工作区时，`memory/` 保存命题和行为，`logs/` 保存轨迹，`sessions/` 保存运行句柄。适配器和 `sub_skills/` 仍使用原工作区根目录。根目录存在旧状态文件时，整组继续使用平铺路径。两种布局同时含有状态文件时会报错，需分别备份并选定一套完整状态。

运行 `python -m demos.evolution_pipeline --export workspace/experiments/run-01` 可在新目录中保留一次实验。`datasets/raw/` 保存原始输入，`datasets/training/` 保存基线与两代候选批次，`datasets/evaluation/` 保存留出集与撤回前后的评测。`sessions/demo.db` 保留检查点。导出目录须为新路径，以防覆盖已有结果。省略 `--export` 使用临时目录。

## 数据契约

| 数据 | 读写责任 | 约束 |
| --- | --- | --- |
| 技能 JSON | `YBSkillLoader` | 动作、条件与回退顺序在加载时校验。示例见 [技能库](../skills/)。 |
| 命题与行为 NDJSON | `YBFilePropositionStore`、`YBBehaviorRegistry` | 每行一条记录，修改时使用文件锁与原子写入。通过存储接口更新。 |
| 执行轨迹 NDJSON | `YBTraceLog` | 每次追加记录动作、结论、耗时和命题 ID。 |
| 历史快照 | `History.dumps/loads`、`SQLiteCheckpoints` | v1 JSON 按运行 ID 保存。写入冲突时重新加载，核对最新状态。 |
| 递归训练样本 | `evaluate_quality` | 样本含唯一 `id`、来源 `group`、整数 `x` 与 `label`。递归行提供前代 `parent`。`origin` 指向当前历史中的数据 ID。 |

提案的 `inputs` 决定失效传播，`parent` 记录演化谱系。发现来源失效时使用 `invalidate`，确认种子后逐项复评。留出集按来源组和特征隔离，评测结果分别记录准确率、相对基线收益和逐代变化。

恢复时先读检查点。`active` 有值时核对实际执行结果，再用 `reconcile` 登记。`needs_plan` 表示已有执行结果待规划。详细样例见 [演化设计](evolution.md)。
