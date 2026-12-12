# SkillPlus — 行为模块 + 命题收敛框架

Python 实现（`ybkit/` 为唯一权威实现；Objective-C 文件已归档至 `archive/`，仅保留出处）。架构领域无关：换 Perception / ActionExecution / Synthesizer 三个实现即可迁移到运维自愈、调试 agent、RPA、工单等任何领域。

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

无论哪条路，产物都是**通过 `YBSkillLoader` 校验的 YBSkill**，后续行为模块的收敛/内化/分支迭代完全共用。`python demos/demo_bootstrap.py` 演示三条入口归一。

编译本身由感知模块（LLM）承担：人给意图 + 提示，编译器起草第 0 代 skill 数据——这仍是"LLM 提供内容"，草稿必须过 loader 校验才进入流程。人退场后，仅在收束连续失败时经 `ClarificationSink` 补一个行为种子。

**人不在场时正确性从哪来**：来自现实，不是人的认可。分工是——感知模块（Agent）负责 observe / execute / synthesize 候选种子（提供内容），行为模块负责 policy / verify / spawn / registry（提供形式与记忆），`verify()` 读的是感知模块从真实世界观测到的状态，是唯一裁判。`python demos/demo_no_human.py` 关掉协作通道实证两种情况：LLM 候选里最终含正确答案 → 行为模块经现实验证内化 → 下次直接复用（`SP -> SP -> SP -> CV -> OK -> OK...`）；LLM 始终猜不出 → 全程挂起、verified 为 0，框架诚实失败而不假装成功。

## 反馈通道：让"幻觉"成为有方向的猜想

幻觉在这个框架里不是要消除的噪声，而是**未实证的想法**——它是"猜想 + 实证"方法唯一的假设原料。若要求 LLM 只说确定正确的话，就没有种子可编译，行为模块退化成只能跑已知 skill 的执行器，遇到新情况只能问人。所以框架不压制幻觉，而是给它一个可被现实证伪的结构（provisional → verify）。

但只有"提出假设 + 现实裁决"还不够——若实证结果不回流，每轮都从零猜，就退化成**盲目试错**而非螺旋收敛。反馈通道补的就是这一半：

| 组件 | 作用 |
|---|---|
| `YBFeedbackItem` | 一条被驳回的假设：动作参数、判据、失败类型、驳回时观测 |
| `YBFailureKind` | 区分 `execution_failed`（动作没跑起来）、`verify_unsatisfied`（跑了但判据不满足）与 `seed_rejected`（种子被行为模块拒绝，压根没执行） |
| `YBSynthesisFeedback` | 命题累积的实证反馈；`rejected_commands()` / `has_tried()` / `summary()` 供下一轮 synthesize 消费 |

机制：

- 每轮收束里，凡验证失败的假设都写入 `p.feedback`（按动作签名去重——同一个错误撞两次只算一条教训）；被行为模块拒绝、没能编译成行为的种子同样记一条（`seed_rejected`，注明拒绝原因），成功的假设不污染反馈。
- feedback **挂在命题上**，随 `propositions.ndjson` 持久化，下次同类场景召回命题时自动带回历史。
- 下一轮 `synthesize(p, state, behavior, feedback)` 拿到它：消费了反馈的感知模块会跳过已驳回方向，逐个逼近；不消费的三参数旧实现行为不变（向后兼容，靠签名检测自动回退）。
- 协作路径给人的问题也附上 `feedback.summary()`——人补种子时同样看得到"已试过什么、错在哪"。

`python demos/demo_feedback.py` 用同一组候选对比：盲猜 Agent 4 轮全卡在第一个错误答案；带反馈 Agent 每轮排除已知错误，第 3 轮收敛。这就是"猜想 + 实证"与"随机试错"的分界。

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

## 安装与测试

克隆后即可运行（仓库为公开仓库）：

```bash
git clone https://github.com/rywan2040/SkillPlus.git
cd SkillPlus
python -m pip install -r requirements.txt       # 运行 MCP 服务
python -m pip install -r requirements-dev.txt   # 开发与测试（包含 pytest）
python -m pytest -q                             # 完整 pytest 套件
```

需要 Python 3.12（MCP 运行时在 3.12 上验证）。

也保留了脚本式回归入口：

```bash
python tests/test_defect_fixes.py
python tests/test_hardening.py
python tests/test_mcp_surface.py
```

## 运行

```bash
python demos/main.py              # 通用演示（模拟世界，跨平台）
python demos/demo_bootstrap.py    # 冷启动：Skill / 指导 / 两者都给
python demos/demo_no_human.py     # 人不在场：自主收敛与诚实失败
python demos/demo_feedback.py     # 反馈通道：盲猜卡住 vs 带反馈收敛
python demos/demo_deploy.py       # 真实话题（发布服务）+ 跨环境分支
python demos/demo_skill_adapter.py # 真实 SKILL.md 适配：GitHub Actions 状态检查
python converter/skillplus_convert.py --help # 通用 SKILL.md 一键转换器
python converter/run_skill_bundle.py --help # 校验/执行转换后的 bundle
python tests/test_defect_fixes.py # 三条正确性不变量回归
python tests/test_guardrails_scripts.py # 执行护栏 + 脚本产物回归
python tests/test_hardening.py    # 工程加固回归
python tests/test_mcp_surface.py  # MCP 工具面回归（需 pip install mcp）
python demos/main_windows.py      # 真实 Windows（读进程表、真开浏览器）
python demos/main_http.py         # HTTP 场景（httpbin.org，依赖外网）
```

`main_windows.py` 会读取真实进程表并可能启动 Edge，但不会强杀浏览器；最后一轮通过一次性忽略已有进程来模拟“全新环境”。它仍会删除 `workspace/` 下的演示状态文件，不建议在有重要状态文件的目录中运行。

入口脚本统一调用 `configure_utf8_output()`，Windows GBK 控制台不会因中文日志编码中断。`YBShellActionExecution` 默认按平台选择 `cmd /c` 或 `sh -c`，也可注入 `shell=[...]`。

`demos/main.py` 输出 6 次运行的生命周期：

1. 无指挥：旧动作模板全失败 → 挂起为未闭合命题
2. 相似召回：LLM 提候选种子 → spawn 成 provisional → 现实检验失败 → rejected
3. 再召回：再次检验 → 置信度继续衰减
4. 自主仍然失败 → 停滞计数继续上升
5. 切协作：人补一个正确行为种子 → 现实验证通过 → verified 内化（Converged）
6. 世界重置、命题已收束 → verified 子行为的 policy 自己命中 → Succeeded（不问人、不用旧模板）

`demos/main.py` 末尾还跑 `demo_branching()`，演示**子行为分支迭代**：同一 intent"登录 GitHub"，家庭 PC（`env_profile=1`）长出 `bitwarden_autofill` 分支，公司 PC（`env_profile=2`）在原有行为上 `grow` 出 `hardware_key` 分支；再次回家庭 PC 时 `policy()` 按 env_guard 直接选中已验证分支（confidence 0.88），不重新 synthesize、不问人。

## 作为 MCP 工具给 Agent 用

`yb_mcp/server.py` 把行为模块暴露成 4 个 MCP 工具，Agent 直接当"感知模块"：框架跑到"该提种子"或"该问人"那一点就停下，把请求交回 Agent，Agent 回答后继续跑完。

```bash
python yb_mcp/server.py --adapter yb_mcp/adapter_demo.py --workspace workspace/mcp
```

| 工具 | 作用 |
|---|---|
| `yb_validate_skill` | 校验一份 skill JSON 能否过 `YBSkillLoader` |
| `yb_run` | 执行 skill；返回 `status` = `done` / `need_seed` / `error` |
| `yb_propose_seed` | 提交候选种子并继续这一轮 |
| `yb_inspect` | 查看命题、已内化的行为分支、最近的执行轨迹 |

**这里没有"标记成功"的工具**：outcome 只由 `verify()` 读现实判定，`status=done` 里的 `outcome` 由框架给出。

- `status=need_seed` 时返回 `channel`（`autonomous` / `collaborative`）、命题快照、观测状态和 `seed_contract`；Agent 用 `yb_propose_seed` 回答，没用上的种子会留到下一轮（`unused_seeds`）。
- 种子必须同时带动作参数（`action_params`，或 `command` / `answer`）和 `verify_expr`。类型不对、表达式语法错、`status` 自称 `verified`/`rejected` 都会在工具边界被拒，不会写进注册表；被行为模块拒绝的种子记一条 `seed_rejected` 反馈。
- **安全边界就是 adapter**：skill 和种子里的动作参数都由 Agent 提供，adapter 决定它们到底会不会真的执行。换成 shell adapter 之前，先想清楚谁在写种子。
- 每个 workspace 落盘 `propositions.ndjson` / `behaviors.ndjson` / `trace.ndjson` / `runs.json`（run 句柄与排队种子）。四者的写入保证并不相同：
  - `propositions.ndjson` / `behaviors.ndjson`：线程锁 + 进程文件锁串行化，`os.replace` 原子替换，且每次变更前先重载磁盘。
  - `runs.json`：`_save_runs()` 用进程文件锁包住原子替换，但**不重载再写**——两个进程共用一个 workspace 时是后写者覆盖先写者（与 `YBBehaviorRegistry` 的约束一致）。
  - `trace.ndjson`：`YBTraceLog.append` 是纯追加写，既没有锁也没有原子替换；进程内由工具的 `_LOCK` 串行，跨进程会交错。
  - 锁只保证不写花、不交错，不保证内容合并。所以一个 workspace 只应由一个服务进程拥有。
- 带 `run_id` 续跑必须传同一份 skill，换 skill 要换 `run_id`——否则排队的种子会被套到新 skill 上。

## 架构

| 组件 | 职责 |
|---|---|
| `YBSkillState` | 键值状态，感知写入，条件读取 |
| `YBCondition` | 表达式求值：`== / != / >= / <= / > / <`，支持 `&&` `||`；构造期校验语法，缺失键进 `unknown_keys` / `missing_keys()`，`strict=True` 直接抛错 |
| `YBPerception` | 协议：怎么读世界 |
| `YBActionExecution` | 协议：怎么执行动作 |
| `YBProcessPerception` | 平台感知进程表（POSIX `ps` / Windows `tasklist`）；探测失败返回错误，不再当成"没在运行" |
| `YBScreenshotPerception` | 截图 → recognizer；`capture` 是必填参数，旧的单参数写法在构造期直接抛 `TypeError`（原先是把空字节喂给识别器） |
| `YBMouseActionExecution` | 必须注入 `click(x, y, double)`；未注入时返回失败，而不是打印一行假装点过 |
| `YBClarificationSink` | 协议：向人/外部请求一个**行为种子** |
| `YBBehaviorSynthesizer` | 协议：感知模块（LLM）提出候选种子（dict 列表）；可选 `feedback` 参数接收实证反馈 |
| `YBFeedbackItem` | 一条被驳回的假设：动作 + 判据 + 失败类型 + 观测 |
| `YBSynthesisFeedback` | 命题累积的实证反馈，`rejected_commands()` / `summary()` 供下一轮 synthesize 消费；随命题持久化 |
| `YBBehavior` | 行为基类：policy + verify + spawn（元规则） |
| `YBSkillBehavior` | 初始行为，消费 `YBSkill` 数据 |
| `YBBehaviorBranch` | 一个流程变体：action + verify + env_guard + 状态；是子行为迭代的最小单位 |
| `YBSeedBehavior` | 由种子编译出的子行为，持有一组分支；policy 按 env_guard 选分支 |
| `YBBehaviorRegistry` | 行为池，按状态分层；`provisional_for_fingerprint` 是召回通道，verified 才当高置信候选 |
| `YBContextFingerprint` | 场景指纹：目标(40%) + 状态(40%) + 已试动作 Jaccard(20%) |
| `YBOpenProposition` | 未闭合命题：失败后挂起，带指纹、置信度和累积的 `feedback` 实证反馈 |
| `YBFilePropositionStore` | ndjson 命题存储：相似度 ≥ 0.50 才召回，置信度只排序；线程锁 + 进程文件锁 + 原子替换，跨实例自动重载 |
| `YBConvergenceScheduler` | 收束调度：连续两轮停滞 → 切协作；`max_attempts` 到顶标 Abandoned |
| `YBSkillExecutor` | 编排器：感知 → 召回 → 收束 → policy 候选 → 执行 → 轮询 verify → 穷尽挂起 |

## 子行为生命周期

| 状态 | 含义 | 置信度 | 谁能产生 |
|---|---|---|---|
| `provisional` | LLM + 行为模块合作合成，未经现实检验 | 0.55 | `spawn()` 默认 |
| `verified` | 现实执行 + `verify()` 通过，可靠可复用 | 0.88 | `registry.register()`（收束后 promote） |
| `rejected` | 验证失败，已衰减，等相似场景召回重试 | 0.25 | `registry.reject()` |

判据写死一条：**合成那一刻不算正确，只有现实执行过 `verify()` 通过才算。** 所以 `synthesize()` 返回种子、`spawn()` 只能产出 provisional，两者都不是"成功"。

### 正确性不变量（三条，含已修复的缺陷）

1. **分支级验证**：`verify_branch()` 只认本次实际执行那个分支的判据，`_poll_verify(..., branch=...)` 传入执行分支；兄弟分支的判据成立不能把一个没通过自己判据的分支救成 verified。兜底 `verify()` 也先按 `env_guard` 过滤，杜绝跨环境误判。
2. **精确晋升**：收束成功后 `register()` 只 promote `passed_branch` 一个分支，绝不再 `_promote_all()`——一个 verified 行为下的 `rejected` 兄弟分支会保持 rejected，等下次召回重试。
3. **命题收敛而非堆积**：召回只按场景相似度判定，置信度仅用于排序（衰减不再让命题"失联"）；失败 `suspend` 用 `find_or_create_open()` 合并进相似命题，feedback/attempts 在同一命题上累积，命题库不无限增长，`max_attempts` 到顶时 `mark_abandoned()` 真正可达。

策略切换用**停滞计数**而非总尝试次数：本轮产生了新假设（feedback 增长）就继续自主探索，连续两轮没有新假设才切协作。这避免"基于新反馈的探索"被误判成撞墙——否则人不在场时会提前切断 LLM 的逐步逼近。

`python tests/test_defect_fixes.py` 是针对这三条不变量的回归测试（12 项）。

### 工程加固（本轮一并修复）

| 注意点 | 修复 |
|---|---|
| 条件求值静默失败 | 畸形表达式构造期抛 `YBConditionError`；缺失键不再让 `env != 'prod'` 静默失真，`unknown_keys` / `missing_keys()` 可诊断，`strict=True` 可硬性拒绝；类型错位写入 `diagnostics` |
| 环境守卫硬编码领域键 | `_guard_from_state()` 只排除调用方声明的 goal-outcome 键（来自 verify 表达式）和布尔值，不再出现 `browser_running` / `registration_succeeded` 等领域名；新分支守卫缺键时打印 `[Guard warning]` |
| 命题存储并发与半写入 | 线程 RLock + 进程文件锁序列化写入，`os.replace` 原子提交，每次变更先重载磁盘；两个 store 实例指向同一文件不会互相覆盖 feedback |
| Shell 执行不可移植 | `YBShellActionExecution` 默认按平台选 `cmd /c` / `sh -c`，支持注入 `shell=[...]` 做测试或替换执行器 |
| 协作种子复制行为 | 人补种子时，若同一 intent 已有 verified 行为但没有可用分支，改为在该行为上 `grow_branch()`，不再注册第二个同 intent 行为；被 rejected 的兄弟分支保持 rejected |
| Windows GBK 控制台中断 | `configure_utf8_output()` 统一重配 stdout/stderr，所有入口脚本已调用 |
| CI 串行 demo 超时风险 | GitHub Actions 拆成独立步骤，设置 job/step `timeout-minutes`，只跑离线 demo + 回归测试（含 `test_mcp_surface.py`，需先 `pip install mcp`），不依赖真实浏览器/外网 |
| Objective-C 原型脱节 | `archive/main.m` / `archive/YBSkillKit.m` / `archive/YBSkillExecutor.m` 顶部标注 ARCHIVED PROTOTYPE；`ybkit/` 是唯一权威实现 |

`python tests/test_hardening.py` 覆盖上述加固点（26 项）。

## 真实 Skill 适配案例：GitHub Actions 状态检查

`market_skills/github/` 收录了 Hermes GitHub Skill（MIT）的相关说明。`demo_skill_adapter.py` 演示完整链路：

```text
SKILL.md → Agent/SkillMdGuidanceCompiler → YBSkill
        → 行为模块执行 → 现实失败 → Agent 提出候选种子
        → 行为模块 verify → verified → 下次直接复用
```

默认使用可控假 `gh`，无需网络：

```bash
python demos/demo_skill_adapter.py
```

连接真实 GitHub（需要已登录 `gh`）：

```bash
python demos/demo_skill_adapter.py --live --repo OWNER/REPO
```

这个案例里，初始编译稿只写了 `gh run list --limit 1`，没有固定 `--repo` 也没有 JSON 输出，行为模块无法验证；Agent 根据现实错误补上 `--repo` 和 `--json`，行为模块验证通过后内化。第三轮不再需要 Agent 提种子，直接由 `verified` 行为指挥。

关键文件：

- `skillmd_compiler.py`：SKILL.md 与 YBSkill 之间的 Agent 编译桥
- `adapters/github_actions.py`：只读 `gh run list` 的感知/执行适配器
- `market_skills/github/`：真实来源 Skill 的适配副本
- `skills/github_actions_status.json`：编译后的第 0 代 YBSkill
- `demo_skill_adapter.py`：端到端协作演示
- `test_skill_adapter.py`：编译器、适配器和收敛流程回归测试

## 通用一键转换器

`converter/skillplus_convert.py` 把任意 `SKILL.md` 或 Skill 目录交给 Agent 编译成 YBSkill，自动补齐 `fallback_order`，通过 `YBSkillLoader` 校验后输出一个可移植 bundle：

```bash
# 单个 SKILL.md
python converter/skillplus_convert.py path/to/SKILL.md --out converted/my_skill

# Skill 目录：把 references/*.md 一起交给 Agent
python converter/skillplus_convert.py path/to/skill-dir --include-references --out converted/my_skill

# 复杂 Skill：把 bundled scripts 也交给 Agent（单文件 50KB，总计 200KB 上限）
python converter/skillplus_convert.py path/to/skill-dir \
  --include-references --include-scripts \
  --out converted/my_skill

# Agent 不知道目标资源时，用显式占位符；转换时替换
python converter/skillplus_convert.py path/to/SKILL.md \
  --out converted/my_skill \
  --set OWNER/REPO=rywan2040/SkillPlus
```

产物：

```text
converted/my_skill/
  bundle.json       # 完整 bundle（版本、来源、skill、adapter、说明）
  skill.json        # 校验后的 YBSkill
  adapter.json      # 通用 CLI/JSON Adapter 契约；无安全通用 Adapter 时不生成
  README.md         # 校验与执行命令
```

只校验、不执行：

```bash
python converter/run_skill_bundle.py converted/my_skill
```

显式允许后执行一次：

```bash
python converter/run_skill_bundle.py converted/my_skill --execute --allow-execution
```

通用 Adapter 的安全边界：

- `observe_command` 是固定 argv，必须输出 JSON；
- `observe_allow_nonzero` / `execution_allow_nonzero` 可显式允许“非零退出码但已产生分析结果”的命令，观察端仍必须输出 JSON；
- 动作命令必须命中 `allowed_prefixes` 白名单；
- 配置了 `resource_flag/resource_value` 时，动作必须固定到同一资源；
- 从不使用 shell，`--execute` 还需要额外的 `--allow-execution`；
- 不是所有 Skill 都能安全映射成 CLI/JSON Adapter；此时 Agent 返回 `adapter: null` 并说明原因，转换器不会伪造可执行能力。

默认 Drafter 使用非交互 Hermes CLI。MSIX 安装若受 WindowsApps 的 `CreateProcess`/DLL ACL 限制，会在当前 Hermes profile 的 `cache/scratch/` 下一次性暂存 Python、依赖和最小 UTF-8 bootstrap；普通安装直接使用 `hermes`。也可用 `--drafter-command "your-agent --mode json"` 指定其他 Agent，提示词通过 stdin 传入。

### 复杂 Skill 实测：Playwright Browser Automation

来源：[magnus919/agent-skills/playwright](https://github.com/magnus919/agent-skills/tree/40d68483ff04e9f34487df1f06927aa717593cda/playwright)（MIT，commit `40d6848`）。该 Skill 包含 19 个文件、8 份 references、`scripts/pwrun`、模板、测试和 evals。

实际转换过程暴露并修复了三类问题：

1. Agent 最初写出条件语法不支持的 `inventory != null`，被 Loader 拒绝；
2. 只给 Markdown 时 Agent 无法判断 `pwrun` 的真实 JSON 结构，诚实返回 `adapter: null`；
3. 加入 `--include-scripts` 后，Agent 选中“只读 inventory”子流程，生成 `python scripts/pwrun inventory --config ... --json`；准备目标 `playwright.config.ts` 后，`run_skill_bundle.py --execute --allow-execution` 返回 `Outcome: Succeeded`。

这说明复杂 Skill 会被压缩成**可验证的最小只读工作流**，而不是把整份浏览器自动化能力假装成已自动执行。

## 执行护栏：超时契约

适配器 spawn 的每个外部命令必须携带超时契约（默认 10s 可覆盖），框架强制注入。缺失即 verify 失败，不允许"裸奔命令"过 verify。

失败指纹新增缺陷类：`NoTimeoutExec`（未配置超时）、`RetryAfterTimeout`（超时后重试同一路径）。

`demos/demo_no_human.py` 环境 C 演示：blind agent 提议挂起命令 → 护栏拒绝（0秒）→ Agent 换正确命令 → 第 2 轮收敛。

## 脚本作为一等收敛产物

收敛产物不只有 YBSkill JSON，还有 `tool-script`——一个能跑的脚本，与 YBSkill 同批收敛。action `kind: "script"` + `params: {"script": "name"}`，adapter 的 `scripts` 字典映射名称到脚本路径。executor 调用时框架强制超时 + 要求 stdout JSON。示例：`scripts/everything_find.py`（es.exe 查询 + JSON 契约 + 100ms 预算 + ripgrep 回退）。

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
| `ybkit/` | 核心包（`core.py` 状态、条件、行为模块、感知/执行协议、指纹、命题、收束、加载器、编排器） |
| `demos/main.py` | 6 次运行演示入口（模拟世界） |
| `demos/main_windows.py` | 真实 Windows 演示 |
| `demos/main_http.py` | HTTP 场景演示 |
| `yb_mcp/server.py` | MCP 工具面：4 个工具，把行为模块交给 Agent 驱动 |
| `yb_mcp/adapter_demo.py` | MCP 演示用 adapter（模拟世界，模块级状态跨 run 保持） |
| `demos/demo_deploy.py` | 真实话题（发布服务）完整流程 + 跨环境分支迭代 |
| `demos/demo_bootstrap.py` | 冷启动：人在场三种方式归一演示 |
| `demos/demo_no_human.py` | 人不在场：Agent + 行为模块靠现实验证自主收敛（及诚实失败） |
| `demos/demo_feedback.py` | 反馈通道：盲猜卡住 vs 带反馈螺旋收敛 |
| `tests/test_defect_fixes.py` | 三条正确性不变量的回归测试（12 项） |
| `tests/test_hardening.py` | 工程加固回归测试（26 项） |
| `tests/test_mcp_surface.py` | MCP 工具面回归测试（52 项，需 `pip install mcp`） |
| `tests/test_regressions.py` | 本轮审查缺陷的回归测试（多动作验证、Abandoned、Loader、子 Skill、幂等性、Windows/HTTP 安全） |
| `tests/test_skill_adapter.py` | 真实 SKILL.md 适配、GitHub Actions Adapter 与端到端收敛测试 |
| `converter/skillplus_convert.py` | 通用 SKILL.md → Agent → YBSkill/Adapter bundle 一键转换 CLI |
| `converter/generic_cli_adapter.py` | 通用 CLI/JSON 感知与白名单执行 Adapter |
| `converter/command_line.py` | Windows/POSIX 命令行拆分，保留带空格路径与反斜杠 |
| `converter/run_skill_bundle.py` | 校验或显式执行转换后的 bundle |
| `tests/test_skillplus_convert.py` | 转换器、Hermes Drafter、占位符与 CLI 回归测试 |
| `tests/test_generic_cli_adapter.py` | 通用 Adapter 路径映射、白名单与资源固定测试 |
| `tests/test_run_skill_bundle.py` | bundle 校验与执行授权测试 |
| `tests/test_ybkit_audit.py` | ybkit 深度审计回归（子 Skill 状态隔离、转义、reject、strict OR、指纹、守卫、分支去重） |
| `tests/test_audit_fixes.py` | 转换器审计修复回归（JSON 提取、占位符、编译器校验） |
| `tests/test_command_line.py` | 命令行拆分回归（Windows 带空格路径） |
| `skillmd_compiler.py` | SKILL.md → YBSkill 的 Agent 编译桥（根目录，供 demos/ 引用） |
| `adapters/github_actions.py` | GitHub Actions 只读感知/执行适配器 |
| `demos/demo_skill_adapter.py` | 市场 Skill 适配与 Agent/行为模块协作演示 |
| `market_skills/github/` | Hermes GitHub Skill（MIT）的适配副本与 CI 排障参考 |
| `skills/github_actions_status.json` | GitHub Actions 检查任务的第 0 代 YBSkill |
| `requirements.txt` / `requirements-dev.txt` | MCP 运行依赖 / 测试依赖 |
| `archive/main.m` / `archive/YBSkillKit.m` / `archive/YBSkillExecutor.m` | 已归档的 Objective-C 原型，仅保留出处；不再维护 |
| `scripts/everything_find.py` | everything-find 示例脚本：es.exe 查询 + JSON 契约 + 100ms 预算 + ripgrep 回退 |
| `tests/test_guardrails_scripts.py` | 执行护栏 + 脚本产物回归测试 |
| `deploy_service.json` | 发布服务 skill 配置示例 |
| `open_browser.json` | 技能配置示例 |
| `workspace/` | 运行产物：`propositions.ndjson`（命题）、`behaviors.ndjson`（行为池）、`trace.ndjson`（轨迹，无锁）、`runs.json`（MCP run 句柄与排队种子），前两者与 `runs.json` 各带一个 `.lock` |
