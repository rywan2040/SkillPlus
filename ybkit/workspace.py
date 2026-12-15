"""Resolve one consistent state layout without moving any existing files."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Workspace:
    root: Path
    memory: Path
    logs: Path
    sessions: Path

    @classmethod
    def open(cls, path: str | Path) -> 'Workspace':
        root = Path(path)
        folders = (root / 'memory', root / 'logs', root / 'sessions')
        files = [('propositions.ndjson', folders[0]), ('behaviors.ndjson', folders[0]),
                 ('trace.ndjson', folders[1]), ('runs.json', folders[2])]
        flat = any((root / name).exists() for name, _ in files)
        if flat and any((folder / name).exists() for name, folder in files):
            raise ValueError('mixed workspace layouts, select a single state root')
        if flat:
            return cls(root, root, root, root)
        for folder in folders:
            folder.mkdir(parents=True, exist_ok=True)
        return cls(root, *folders)

    @property
    def propositions(self) -> Path:
        return self.memory / 'propositions.ndjson'

    @property
    def behaviors(self) -> Path:
        return self.memory / 'behaviors.ndjson'

    @property
    def trace(self) -> Path:
        return self.logs / 'trace.ndjson'

    @property
    def runs(self) -> Path:
        return self.sessions / 'runs.json'

    def dataset_dir(self, kind: str) -> Path:
        if kind not in ('raw', 'training', 'evaluation'):
            raise ValueError('unknown dataset category')
        folder = self.root / 'datasets' / kind
        folder.mkdir(parents=True, exist_ok=True)
        return folder
