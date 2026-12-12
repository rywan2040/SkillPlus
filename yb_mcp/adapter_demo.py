"""yb_mcp/server.py 的示例 adapter：极简"启动应用"领域。

真实使用时换成你自己的领域：build() 返回的 perception / execution 决定
"怎么观测现实"和"怎么执行动作"，其余（命题库、行为注册表、trace）由
yb_mcp/server.py 按 workspace 统一落盘。

用法:
    python yb_mcp/server.py --adapter yb_mcp/adapter_demo.py --workspace workspace/mcp
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from ybkit import YBActionExecution, YBPerception, YBSkillState


class World:
    """正确命令只有一条，其余猜测都不改变现实。"""

    def __init__(self) -> None:
        self.running = False
        self.last = ""


WORLD = World()  # 模块级：同一进程内多次 run 之间保持现实状态


class Perception(YBPerception):
    def observe(self):
        s = YBSkillState()
        s.set_bool("app_running", WORLD.running)
        s._values["app_env"] = "office"
        return s, None


class Execution(YBActionExecution):
    def execute(self, action, state):
        cmd = action.params.get("command", "")
        WORLD.last = cmd
        WORLD.running = (cmd == "launch app --profile=office")
        print(f"  [执行] '{cmd}' -> {'running' if WORLD.running else 'no effect'}")
        return True, None


def build(workspace: Path) -> dict:
    return {"perception": Perception(), "execution": Execution()}
