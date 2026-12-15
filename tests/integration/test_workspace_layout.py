import json
from pathlib import Path

import pytest

from demos.experiments.evolution_pipeline import pipeline
from yb_mcp import server
from ybkit.workspace import Workspace


def test_new_workspace_and_training_exports(tmp_path):
    paths = Workspace.open(tmp_path)
    assert paths.propositions == tmp_path / 'memory/propositions.ndjson'
    assert paths.trace == tmp_path / 'logs/trace.ndjson'
    result = pipeline(paths.sessions / 'demo.db', export=paths)
    for kind, name in [('raw', 'raw'), ('training', 'original'), ('evaluation', 'independent')]:
        assert (paths.dataset_dir(kind) / f'{name}.json').is_file()
    for phase in ['before', 'after']:
        path = paths.dataset_dir('evaluation') / f'{phase}.json'
        assert json.loads(path.read_text())['rows'] == result[phase]
    with pytest.raises(ValueError):
        paths.dataset_dir('../other')


def test_legacy_workspace_stays_flat_and_new_runs_are_isolated(tmp_path):
    adapter = str(Path(server.__file__).with_name('adapter_demo.py'))
    trace = tmp_path / 'trace.ndjson'
    trace.write_text('{"seq":42}\n')
    server._init(adapter, str(tmp_path))
    assert server._do_inspect('')['recent_trace'] == [{'seq': 42}]
    server._save_runs()
    assert (tmp_path / 'runs.json').exists()
    assert not (tmp_path / 'memory').exists()
    server._init(adapter, str(tmp_path / 'new'))
    assert server._CTX['runs_path'] == tmp_path / 'new/sessions/runs.json'
    assert server._do_inspect('')['recent_trace'] == []
    assert trace.read_text() == '{"seq":42}\n'


def test_mixed_layout_requires_explicit_resolution(tmp_path):
    paths = Workspace.open(tmp_path)
    paths.trace.touch()
    (tmp_path / 'runs.json').touch()
    with pytest.raises(ValueError, match='mixed'):
        Workspace.open(tmp_path)
