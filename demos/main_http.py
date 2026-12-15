"""Legacy entry for demos.environments.main_http."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.environments.main_http import cli
    cli()
else:
    from demos.environments import main_http as implementation
    sys.modules[__name__] = implementation
