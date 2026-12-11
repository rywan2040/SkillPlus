# SkillPlus — 行为模块 + 命题收敛框架

Python 实现（源自 Objective-C 原型 YBSkillKit.m / YBSkillExecutor.m）。架构领域无关：换 Perception / ActionExecution / Synthesizer 三个实现即可迁移到运维自愈、调试 agent、RPA、工单等任何领域。

## 两个模块

框架遵循"感知模块 + 行为模块"的双模块结构：

| 模块 | 由谁承担 | 职责 |
|---|---|---|
| **感知模块** | LLM agent（Hermes / WorkBuddy / Claude Code）或脚本 | 读世界（observe）、执行动作（execute）、用 LLM 提出候选种子（synthesize） |
| **行为模块** | `YBBehavior` 及其子类 | 决定"做什么"（policy）、判断"怎么算成功"（verify）、持有"怎么把种子变成子行为"的元规则（spawn） |

**要点**：LLM 只提供内容，行为模块决定形式。感知模块 `synthesize()` 返回的是**候选种子（dict）**，不是行为；种子经行为模块的 `spawn()` 才编译成子行为。

## 冷启动：人在场的三种方式

人不一定以 skill 的形式出现。`bootstrap_skill()` 把三种介入方式归一到同一个 `YBSkill`：

| 人提供 | 处理 |
|---|---|
| 只给 Skill，不给指导 | 直接用该 skill |
| 只给指导，不给 Skill | `YBGuidanceCompiler` 先把指导编译成 skill 草稿，再加载 |
| 两者都给 | 以 Skill 为主，指导不参与启动 |

无论哪条路，产物都是**通过 `YBSkillLoader` 校验的 YBSkill**，后续行为模块的收敛/内化/分支迭代完全共用。`python demo_bootstrap.py` 演示三条入口归一。

编译本身由感知模块（LLM）承担：人给意图 + 提示，编译器起草第 0 代 skill 数据——这仍是"LLM 提供内容"，草稿必须过 loader 校验才进入流程。人退场后，仅在收束连续失败时经 `ClarificationSink` 补一个行为种子。

**人不在场时正确性从哪来**：来自现实，不是人的认可。分工是——感知模块（Agent）负责 observe / execute / synthesize 候选种子（提供内容），行为模块负责 policy / verify / spawn / registry（提供形式与记忆），`verify()` 读的是感知模块从真实世界观测到的状态，是唯一裁判。`python demo_no_human.py` 关掉协作通道实证两种情况：LLM 候选里最终含正确答案 → 行为模块经现实验证内化 → 下次直接复用（`SP->SP->CV->CV->OK...`）；LLM 始终猜不出 → 全程挂起、verified 为 0，框架诚实失败而不假装成功。

## 反馈通道：让"幻觉"成为有方向的猜想

幻觉在这个框架里不是要消除的噪声，而是**未实证的想法**——它是"猜想 + 实证"方法唯一的假设原料。若要求 LLM 只说确定正确的话，就没有种子可编译，行为模块退化成只能跑已知 skill 的执行器，遇到新情况只能问人。所以框架不压制幻觉，而是给它一个可被现实证伪的结构（provisional → verify）。

但只有"提出假设 + 现实裁决"还不够——若实证结果不回流，每轮都从零猜，就退化成**盲目试错**而非螺旋收敛。反馈通道补的就是这一半：

| 组件 | 作用 |
|---|---|
| `YBFeedbackItem` | 一条被现实驳回的假设：动作参数、判据、失败类型、驳回时观测 |
| `YBFailureKind` | 区分 `execution_failed`（动作没跑起来）与 `verify_unsatisfied`（跑了但判据不满足） |
| `YBSynthesisFeedback` | 命题累积的实证反馈；`rejected_commands()` / `has_tried()` / `summary()` 供下一轮 synthesize 消费 |

机制：

- 每轮收束里，凡验证失败的假设都写入 `p.feedback`（按动作签名去重——同一个错误撞两次只算一条教训）；成功的假设不污染反馈。
- feedback **挂在命题上**，随 `propositions.ndjson` 持久化，下次同类场景召回命题时自动带回历史。
- 下一轮 `synthesize(p, state, behavior, feedback)` 拿到它：消费了反馈的感知模块会跳过已驳回方向，逐个逼近；不消费的三参数旧实现行为不变（向后兼容，靠签名检测自动回退）。
- 协作路径给人的问题也附上 `feedback.summary()`——人补种子时同样看得到"已试过什么、错在哪"。

`python demo_feedback.py` 用同一组候选对比：盲猜 Agent 4 轮全卡在第一个错误答案；带反馈 Agent 每轮排除已知错误，第 3 轮收敛。这就是"猜想 + 实证"与"随机试错"的分界。

## 核心思想

```
尝试 → 失败 → 挂起为「未闭合命题」（带场景指纹）
→ 相似场景路过时召回 → 感知模块提种子 + 行为模块 spawn 成 provisional 子行为
→ 现实执行 + verify 判据检验
     ├─ 通过 → verified，收束命题，内化为高置信行为
     └─ 失败 → recorded 为 feedback（写回命题，含失败类型+观测）
              → rejected，置信度衰减，等下次召回再试
→ 再遇同类场景召回该命题：
     ├─ 把累积 feedback 交给下一轮 synthesize → 感知模块跳过已驳回方向（FEEDBACK 通道）
     ├─ 命中的环境有 verified 分支 → 直接接管，不再问人
     ├─ 未确认(rejected/provisional)子行为 → 召回来重新验证（RECALL 通道）
     └─ 新环境（没有任何分支匹配）→ 在原有行为上 grow 一个新分支（ITERATION）
```

不是"等人"，是"下次路过顺手解"。不是"报错终态"，是"挂起为命题等召回"。**合成 ≠ 正确**：合成出来的子行为是假设（provisional），只有现实检验通过才算数。

**子行为 = 一个 intent 下的多个分支变体**：同一个行为（如"登录 GitHub"）可以挂多个分支，每个分支绑定一个环境 `env_guard`（家庭 PC 用 Bitwarden 自动填充、公司 PC 用硬件密钥），或代表同一流程的一次改进。新环境到来时长出新分支，而不是覆盖已验证的分支——这就是 Agent + 行为模块的自我迭代。

## 运行

```bash
python main.py           # 通用演示（模拟世界，跨平台）
python main_windows.py   # 真实 Windows（读进程表、真开浏览器）
python main_http.py      # HTTP 场景（httpbin.org）
python demo_feedback.py  # 反馈通道：盲猜卡住 vs 带反馈收敛
```

`main.py` 输出 5 次运行的生命周期：

1. 无指挥：旧动作模板全失败 → 挂起为未闭合命题
2. 相似召回：LLM 提候选种子 → spawn 成 provisional → 现实检验失败 → rejected
3. 再召回：再次检验 → 置信度继续衰减
4. 自主连续失败 ≥2 → 切协作：人补一个正确行为种子 → 检验通过 → verified 内化
5. 世界重置、命题已收束 → verified 子行为直接接管，自主成功

`main.py` 末尾还跑 `demo_branching()`，演示**子行为分支迭代**：同一 intent"登录 GitHub"，家庭 PC（`env_profile=1`）长出 `bitwarden_autofill` 分支，公司 PC（`env_profile=2`）在原有行为上 `grow` 出 `hardware_key` 分支；再次回家庭 PC 时 `policy()` 按 env_guard 直接选中已验证分支（confidence 0.88），不重新 synthesize、不问人。

## 架构

| 组件 | 职责 |
|---|---|
| `YBSkillState` | 键值状态，感知写入，条件读取 |
| `YBCondition` | 表达式求值：`== / != / >= / <= / > / <`，支持 `&&` `||` |
| `YBPerception` | 协议：怎么读世界 |
| `YBActionExecution` | 协议：怎么执行动作 |
| `YBClarificationSink` | 协议：向人/外部请求一个**行为种子** |
| `YBBehaviorSynthesizer` | 协议：感知模块（LLM）提出候选种子（dict 列表）；可选 `feedback` 参数接收实证反馈 |
| `YBFeedbackItem` | 一条被现实驳回的假设：动作 + 判据 + 失败类型 + 观测 |
| `YBSynthesisFeedback` | 命题累积的实证反馈，`rejected_commands()` / `summary()` 供下一轮 synthesize 消费；随命题持久化 |
| `YBBehavior` | 行为基类：policy + verify + spawn（元规则） |
| `YBSkillBehavior` | 初始行为，消费 `YBSkill` 数据 |
| `YBBehaviorBranch` | 一个流程变体：action + verify + env_guard + 状态；是子行为迭代的最小单位 |
| `YBSeedBehavior` | 由种子编译出的子行为，持有一组分支；policy 按 env_guard 选分支 |
| `YBBehaviorRegistry` | 行为池，按状态分层；`provisional_for_fingerprint` 是召回通道，verified 才当高置信候选 |
| `YBContextFingerprint` | 场景指纹：目标(40%) + 状态(40%) + 已试动作 Jaccard(20%) |
| `YBOpenProposition` | 未闭合命题：失败后挂起，带指纹、置信度和累积的 `feedback` 实证反馈 |
| `YBFilePropositionStore` | ndjson 命题存储，召回阈值 = 相似度 × 置信度 ≥ 0.50；查询无副作用，召回显式 |
| `YBConvergenceScheduler` | 收束调度：自主 2 次 → 强制切协作 → 撞墙标 Abandoned |
| `YBSkillExecutor` | 编排器：感知 → 召回 → 收束 → policy 候选 → 执行 → 轮询 verify → 穷尽挂起 |

## 子行为生命周期

| 状态 | 含义 | 置信度 | 谁能产生 |
|---|---|---|---|
| `provisional` | LLM + 行为模块合作合成，未经现实检验 | 0.55 | `spawn()` 默认 |
| `verified` | 现实执行 + `verify()` 通过，可靠可复用 | 0.88 | `registry.register()`（收束后 promote） |
| `rejected` | 验证失败，已衰减，等相似场景召回重试 | 0.25 | `registry.reject()` |

判据写死一条：**合成那一刻不算正确，只有现实执行过 `verify()` 通过才算。** 所以 `synthesize()` 返回种子、`spawn()` 只能产出 provisional，两者都不是"成功"。

## YBSkill 是什么

`YBSkill` 是**纯数据**（一份 JSON 配置）：

```json
{
  "name": "open_browser",
  "goal": "打开浏览器",
  "actions": [
    {"name": "...", "kind": "shell", "params": {...},
     "pre": "...", "post": "...", "timeout": 0.8, "poll_interval": 0.2}
  ],
  "fallback_order": ["..."],
  "sub_skills": []
}
```

**作用**：它是框架启动时的"第 0 代地图"——没有它，系统不知道任何可执行的动作。由 `YBSkillLoader` 从 JSON 加载并校验（状态键、fallback 引用）。`YBSkillBehavior`（初始行为）消费它：`policy()` 从 `fallback_order` 取候选动作，`verify_expression()` 从 `post` 取判据字符串。

**关键区分**：YBSkill 是**数据，不是行为**。它不做决策；决策在 `YBBehavior`。新内化的子行为 policy 置信度（verified 0.88）会盖过 YBSkill 的 fallback（0.55）。

## 衍生到其他领域

只需换三个实现：

1. **感知**：怎么读世界（日志/指标 → 传感器/API）
2. **断言**：行为模块的 `verify()` 怎么定义成功（健康检查 / 测试通过 / 数据正确）
3. **指纹**：怎么算相似（告警签名 / 错误堆栈 / 意图聚类）

骨架一行不动。

## 文件

| 文件 | 说明 |
|---|---|
| `ybkit.py` | 核心库（状态、条件、行为模块、感知/执行协议、指纹、命题、收束、加载器、编排器） |
| `main.py` | 5 次运行演示入口（模拟世界） |
| `main_windows.py` | 真实 Windows 演示 |
| `main_http.py` | HTTP 场景演示 |
| `demo_deploy.py` | 真实话题（发布服务）完整流程 + 跨环境分支迭代 |
| `demo_bootstrap.py` | 冷启动：人在场三种方式归一演示 |
| `demo_no_human.py` | 人不在场：Agent + 行为模块靠现实验证自主收敛（及诚实失败） |
| `deploy_service.json` | 发布服务 skill 配置示例 |
| `open_browser.json` | 技能配置示例 |
