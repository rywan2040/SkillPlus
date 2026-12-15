"""Legacy entry for demos.basic.demo_bootstrap."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.basic.demo_bootstrap import cli
    cli()
else:
    from demos.basic import demo_bootstrap as implementation
    sys.modules[__name__] = implementation
