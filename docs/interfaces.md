# 接口手册

业务代码可从 `ybkit` 和 `ybkit.evolution` 导入。`ybkit.core` 和演化层原模块路径保留兼容导出。具体测试见 [执行器接口验收](../tests/core/test_engine_interfaces.py)。

## 组装技能执行器

AI模型通过适配器获取观测和执行动作。`YBPerception` 和适配器键 `perception` 保留原名，专指观测接口。

传入 `convergence=None` 会跳过开放命题的收敛，保留常规执行和挂起记录。常规执行时，初始或动作后观测出错会挂起并记录 `ObservationFailed`，不会用部分状态判定成功。已召回的分支通过自身判据后才会晋升。

```python
from ybkit import YBSkillExecutor
from ybkit.engine.interfaces import (
    YBPerception, YBActionExecution, PropositionStore, BehaviorRegistry,
    Convergence, TraceSink,
)

def compose(sensor: YBPerception, actions: YBActionExecution,
            store: PropositionStore, registry: BehaviorRegistry,
            scheduler: Convergence, trace: TraceSink):
    return YBSkillExecutor(sensor, actions, store, registry, scheduler, trace)
```

`observe()` 返回状态与错误，`execute(action, state)` 返回成功标记与错误。`run_skill(skill)` 返回结果、失败详情和命题 ID 的三元组。替换命题库、注册表、调度器或日志实现时，按 [接口声明](../ybkit/engine/interfaces.py) 提供方法。运行时协议检查只验证成员存在，业务语义由测试覆盖。

## 组装演化运行时

```python
from ybkit.evolution.data import Dataset, Proposal
from ybkit.evolution.behavior import Evolution, SQLiteCheckpoints, run_behavior
from ybkit.evolution.learning import evaluate_quality

def create_runtime(path, observe, verify, plan):
    return Evolution(SQLiteCheckpoints(path), {'behavior@1': run_behavior},
                     observe, {'exact@1': verify}, plan)
```

程序接收提案和有序数据集列表，产出单个数据集。观测器将提案与输出转成观测列表。验证器接收历史、提案、输出及观测，返回 `Verdict`。规划器从历史生成后续提案列表。检查点实现提供 `read` 和原子比较写入 `commit`。完整调用见 [联动演示](../demos/experiments/evolution_pipeline.py)。
