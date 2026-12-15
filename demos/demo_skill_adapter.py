"""Legacy entry for demos.environments.demo_skill_adapter."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.environments.demo_skill_adapter import cli
    cli()
else:
    from demos.environments import demo_skill_adapter as implementation
    sys.modules[__name__] = implementation
