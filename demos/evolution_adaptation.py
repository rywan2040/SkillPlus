"""Legacy entry for demos.experiments.evolution_adaptation."""
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from demos.experiments.evolution_adaptation import cli
    cli()
else:
    from demos.experiments import evolution_adaptation as implementation
    sys.modules[__name__] = implementation
