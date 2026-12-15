"""Legacy entry for demos.experiments.evolution."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.experiments.evolution import cli
    cli()
else:
    from demos.experiments import evolution as implementation
    sys.modules[__name__] = implementation
