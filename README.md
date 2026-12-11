# SkillPlus — 技能执行 + 命题式收敛框架

Python 移植版。源自 Objective-C 原型（YBSkillKit.m / YBSkillExecutor.m），架构领域无关：换 Perception / ActionExecution / ClarificationSink 三个实现即可衍生到运维自愈、调试 agent、数据管道、客服工单等任何领域。

## 核心思想

```
尝试 → 失败 → 挂起为「未闭合命题」（带场景指纹）
→ 相似场景路过时召回 → 自主收束 / 协作补维度 → 维度内化 → 再遇到直接成功
```

不是「等人」，是「下次路过顺手解」。不是「报错终态」，是「挂起为命题等召回」。

## 运行

```bash
python main.py
```

输出 5 次运行的生命周期：
1. 无指挥：旧动作模板全失败 → 挂起为未闭合命题
2. 相似召回 → 自主收束失败 → 置信度衰减
3. 再召回 → 自主收束失败 → 置信度再衰减
4. 自主连续失败 ≥2 → 强制切协作 → 人补「入口别名」→ 收束 → 维度内化
5. 维度已内化 → 候选集自主生成 shell 动作 → 成功

最后打印 `propositions.ndjson`（命题索引）和 `trace.ndjson`（执行轨迹）。

## 架构

| 组件 | 职责 |
|---|---|
| `YBSkillState` | 键值状态，感知写入，条件读取 |
| `YBCondition` | 表达式求值：`key == / != / > / < true\|false\|数字\|字符串`，支持 `&&` `||` |
| `YBPerception` | 协议：怎么读世界（进程查询 / 截图识别 / 组合） |
| `YBActionExecution` | 协议：怎么执行动作（鼠标 / shell / 领域特定） |
| `YBClarificationSink` | 协议：协作时向人请求模型采样不到的变量 |
| `YBContextFingerprint` | 场景指纹：目标(40%) + 状态(40%) + 已试动作 Jaccard(20%) |
| `YBOpenProposition` | 未闭合命题：失败后挂起，带指纹和置信度 |
| `YBFilePropositionStore` | ndjson 持久化命题存储，召回阈值 = 相似度 × 置信度 ≥ 0.50 |
| `YBDimensionRegistry` | 维度内化：人补过的值注册为自主采样维度 |
| `YBConvergenceScheduler` | 收束调度：自主 2 次 → 强制切协作 → 撞墙标 Abandoned |
| `YBSkillExecutor` | 编排器：感知 → 召回 → 收束 → 候选 → 执行 → 轮询后置断言 → 穷尽挂起 |

## 衍生到其他领域

只需换三个实现：
1. **感知**：怎么读世界（日志/指标 → 传感器/API）
2. **断言**：怎么定义成功（健康检查 / 测试通过 / 数据正确）
3. **指纹**：怎么算相似（告警签名 / 错误堆栈 / 意图聚类）

骨架一行不动。

## 文件

| 文件 | 说明 |
|---|---|
| `ybkit.py` | 核心库（状态、条件、感知、执行、指纹、命题、收束、加载器） |
| `main.py` | 5 次运行演示入口 |
| `open_browser.json` | 技能配置示例 |
