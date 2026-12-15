"""Legacy entry for demos.environments.main."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.environments.main import cli
    cli()
else:
    from demos.environments import main as implementation
    sys.modules[__name__] = implementation
