"""Legacy entry for demos.basic.demo_no_human."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.basic.demo_no_human import cli
    cli()
else:
    from demos.basic import demo_no_human as implementation
    sys.modules[__name__] = implementation
