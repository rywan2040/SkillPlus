"""Legacy entry for demos.basic.demo_feedback."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.basic.demo_feedback import cli
    cli()
else:
    from demos.basic import demo_feedback as implementation
    sys.modules[__name__] = implementation
