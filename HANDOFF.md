# SkillPlus 开发续接

六项拆分和首轮 BUG-001 至 BUG-023 修复已完成。先读 [文件夹结构说明书](文件夹结构说明书.md) 和 [5W2H 与设计决策](docs/evolution.md)，再核对工作树和测试。保留上一阶段尚未提交的改动，尤其是旧执行器、转换器、MCP 和回归测试。Horon 只作思路参考，没有引入其代码或服务依赖。

## 排查前快速检查

在项目根目录使用已安装依赖的 Python 环境运行以下命令。本次 7 项通过，覆盖核心接口、26 个演化导出、14 个演示导入别名和工作区布局。演示导入检查不执行实际演示。

```bash
python -m pytest -q tests/core/test_engine_interfaces.py tests/integration/test_import_compatibility.py tests/integration/test_workspace_layout.py
```

## 模块拆分后的开发入口

依次完成核心、演化、演示、测试、文档和工作区六项拆分。核心实现进入 `ybkit/engine/`，保留 `ybkit.core` 入口。演化实现按 data、behavior、learning 分组。演示按 basic、environments、experiments 分组。顶层演示和四个旧测试脚本仅用于兼容，修改实现请进入子目录。见 [架构](docs/architecture.md)、[接口](docs/interfaces.md) 和 [数据规范](docs/data.md)。

全量 `python -m pytest -q --tb=short` 为 252 passed（修复前 206 项，新增 46 项）。旧 MCP 和技能包工作区沿用平铺数据，新工作区使用 `Workspace.open`。当前测试环境无 `ps`，已验证缺失错误和模拟进程列表匹配。下方按开发先后保留历史验收记录。

项目统一称为 AI模型。`YBPerception` 和 `perception` 继续表示观测接口，详见 [接口手册](docs/interfaces.md)。检查失败现在会使 pytest 失败。旧版基础行为缺少状态时按 provisional 重新验证。MCP 读取运行表出错时停止加载，请先保留原文件并核实内容。

## 进度与验收顺序

1. 旧契约已核对。`YBSkillExecutor.run_skill` 返回 outcome、failure、proposition_id，原有 NDJSON 和三元组保持原样。
2. `ybkit/evolution/model.py` 已建立 v1 数据结构。结构单测 5 passed，覆盖 JSON 往返、非法引用、分支与深化。
3. `ybkit/evolution/` 已完成 v1 可选 API。`model.py` 定义数据、关系和复评，`runtime.py` 提供处理、观测、验证、规划、SQLite 检查点和旧执行器桥，`metrics.py` 提供分组统计和同范围单输入复用建议。公开入口为 `ybkit.evolution`。
4. 验收通过。两个 Python 进程共享临时数据库，首轮 draft 后 pending 为 compact、clean，次轮 best 为 clean。运行 `python -m pytest -q --tb=short` 得到 135 passed，含 13 项新测试。旧框架的 122 项仍通过。未修改旧执行链。没有在真实桌面录屏或启动外部模型。开发变更尚未提交。

5. 数据交互与自我观察阶段全量 144 passed。`exchange.py` 提供 enrich 和 observations。`python -m demos.evolution_benchmark` 比较六场景三策略，18 次合成运行无样例定义的误接受。相同报告和同结构新内容复用从 3 步降到 1 步。长标题复用失败后折行，2 步通过。窄屏未复用，缺失观测为未知，事后反证撤回通过。假设与适用范围见说明书。
6. 08 完成。`issues.py` 的 EvidenceExchange 绑定运行和判据，按本次交互登记缺失和冲突。`core.py` 增加 register_missing 与 converge_once，专用 evidence.ndjson 按精确 ID 写入，保留旧执行链。`python -m demos.evolution_evidence` 重开存储后补证，开放数 2 → 0。`python -m pytest -q tests/evolution/test_evidence_exchange.py tests/evolution/test_exchange.py` 为 20 passed，全量 155 passed。覆盖并发、去重、快照隔离、证据不足和原值保护。

7. 09 环境适应已完成离线验证。`environment.py` 提供 confirm_environment，复用 08 精确命题，按允许维度核对探针。`python -m demos.evolution_adaptation` 在 4 字符宽下 2 步通过，窄屏和原宽屏各 1 步复用。`python -m pytest -q tests/evolution/test_environment.py` 得到 14 passed，全量 169 passed。覆盖多维分批补证、重启、反证与预算。具体折行策略在示例中，尚未接入真实环境探针。

8. 附加模块：语义与关联召回。`recall.py` 在传入快照中匹配目标文本、种子数据集、步骤、范围和开放命题，保留词项、一跳关系和复评状态。仅历史有效 best 在 `suggest` 的目标、范围、判据、程序许可和输入约束通过后生成提案。跨环境命中不产生提案。`python -m demos.evolution_recall` 演示复用与父子关系。召回专项 7 passed，全量 176 passed。召回不是语义正确性或因果证据，不扫描磁盘，不用外部模型。此模块不计为原路线阶段 10 或 11。

10. 数据依赖和失效传播已完成。`History.affected` 沿 inputs 定位后代。`Evolution.invalidate` 持久化选择性失效，独立分支可继续。先 confirm_seed，再逐步 review。普通复评失败不自动撤销下游数据。
11. 自动生成与验证行为程序已完成。`synthesis.py` 在七种列表操作中有界搜索，训练拟合后留出验证一次，通过后用 `behavior@1` 执行并独立验收。
12. 递归数据质量与训练收益评测已完成离线实验。`quality.py` 按来源组、父样本和失效状态筛选，逐代重训一维最近中心分类器。`python -m demos.evolution_pipeline` 在临时 SQLite 中联动 10 至 12。准确率 50% → 100% → 100%，撤回后回到 50%。留出仅两条，真实模型收益未验证。

三阶段专项 `python -m pytest -q tests/evolution/test_dependencies.py tests/evolution/test_synthesis.py tests/evolution/test_quality.py` 得到 23 passed。全量 `python -m pytest -q --tb=short` 得到 199 passed，耗时 33.82 秒。

## 新会话从这里继续

先读 `docs/evolution.md` 和 `tests/evolution/test_evolution_runtime.py`，运行 `python -m pytest -q tests/evolution/test_evolution_model.py tests/evolution/test_evolution_runtime.py`。运行示例用 `python -m demos.evolution --steps 1` 再 `python -m demos.evolution --steps 2`。默认数据库为 `workspace/demos/evolution/report.sqlite`，run_id 为 `report`。此前验收使用临时路径，不依赖遗留数据库。复用同一文件可接续。若 active 非空，先核实外部结果并 reconcile，勿直接重做。

补证恢复时保留原交互快照和累计证据，重建相同判据后重放 resolve。命题逐条提交，未与 SQLite 共用事务。来源独立性、重复键定位和时效性由领域判据核实。环境补证后按说明书 09 重新规划。召回接入时显式传入历史与开放命题库，并提供概念别名与程序描述。原有 MCP、转换器和真实屏幕适配尚未接入新层。

当前环境 Python 3.12 在 `/tmp/skillplus.Jff8UZ/venv/bin/python`。新环境可安装 `requirements-dev.txt` 后运行 `python -m pytest -q`。开发交接和运行时任务检查点分别保存，避免依赖聊天记录。
