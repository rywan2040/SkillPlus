# 模块架构

从 [文件夹结构说明书](../文件夹结构说明书.md) 找目录，从 [接口手册](interfaces.md) 查调用方式，从 [数据规范](data.md) 查存储边界。

## 技能执行

项目统一使用 **AI模型** 指负责提出候选种子、通过适配器观测环境和执行动作的一方。离线演示可用脚本模拟这一角色。行为模块根据观测验证候选，决定能否晋升和复用。

`YBSkillLoader → YBSkillExecutor → observe → policy → execute → verify`

执行器通过状态和上下文指纹寻找已验证行为及待复验分支。动作耗尽后，命题库登记未闭合目标。相似状态再次出现时，调度器选择自主或协作收敛。反馈随命题保留，验证过的行为交给注册表。执行器独立写出轨迹。

| [engine](../ybkit/engine/) 内的模块 | 负责的决策或数据 |
| --- | --- |
| `types`、`state`、`skills` | 枚举与错误、状态及条件求值、技能数据和加载 |
| `ports`、`interfaces` | 基础抽象类与可替换的依赖协议 |
| `perception`、`actions` | 实际观测和动作后端 |
| `seeds`、`synthesis`、`feedback` | 候选参数检查、合成器调用、失败反馈 |
| `behavior`、`registry` | 行为与分支、持久化和晋升 |
| `propositions`、`store`、`storage` | 指纹与命题、命题读写、文件锁和执行日志 |
| `convergence`、`executor` | 策略选择、执行编排与子技能调用 |

## 演化与评测

[data](../ybkit/evolution/data/) 持有历史、交换规则与补证接口。[behavior](../ybkit/evolution/behavior/) 负责提案执行、验证、环境适应、关联召回和生成程序。[learning](../ybkit/evolution/learning/) 基于快照统计与训练。召回通过 `suggest` 请求复用建议。执行器与演化运行时用 `skill_program` 连接，效果判据由调用方提供。

演示在 [basic](../demos/basic/)、[environments](../demos/environments/) 和 [experiments](../demos/experiments/) 中组装依赖。顶层脚本保留旧命令。新增业务逻辑放入实现模块，由演示调用公开接口。
