"""Legacy entry point. The suite lives in integration/test_mcp_tools.py."""
from pathlib import Path
from runpy import run_path

_suite = Path(__file__).resolve().parent / 'integration' / 'test_mcp_tools.py'
if __name__ == '__main__':
    run_path(str(_suite), run_name='__main__')
else:
    globals().update({name: obj for name, obj in run_path(str(_suite)).items()
                      if name.startswith('test_')})
