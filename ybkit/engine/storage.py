from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

try:  # POSIX file locking
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:  # Windows file locking
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None


# ---------------------------------------------------------------------------
# Shared ndjson persistence primitives
# ---------------------------------------------------------------------------

@contextmanager
def _file_lock(url: Path, thread_lock: "threading.RLock") -> Iterator[None]:
    """Serialize access to `url` across threads (RLock) and processes (OS lock).

    The lock file sits next to the data file so every instance over the same
    path contends on the same lock.
    """
    lock_path = url.with_name(url.name + ".lock")
    with thread_lock:
        url.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+b") as lf:
            lf.seek(0, os.SEEK_END)
            if lf.tell() == 0:
                lf.write(b"0")
                lf.flush()
            lf.seek(0)
            if fcntl is not None:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lf.seek(0)
                if fcntl is not None:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)


def _atomic_write_lines(url: Path, lines: list[str]) -> None:
    """Write ndjson lines through a temp file + os.replace.

    A reader either sees the previous file or the complete new one, never a
    half-written line.
    """
    tmp = url.with_name(
        f".{url.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        os.replace(tmp, url)
    finally:
        if tmp.exists():
            tmp.unlink()


# ---------------------------------------------------------------------------
# Trace log (ndjson)
# ---------------------------------------------------------------------------

class YBTraceLog:
    def __init__(self, url: str | Path) -> None:
        self._url = Path(url)

    def append(self, skill: str, actions_tried: list[str], success_at_action: str | None,
               retries: int, duration: float, outcome: str, proposition_id: str | None,
               low_conf_probe: bool, error_type: str | None = None,
               error_msg: str | None = None) -> None:
        row = {
            "skill": skill, "actionsTried": actions_tried,
            "successAtAction": success_at_action or "", "retries": retries,
            "duration": duration, "outcome": outcome,
            "propositionId": proposition_id or "", "lowConfidenceProbe": low_conf_probe,
            "errorType": error_type or "", "errorMsg": error_msg or "",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._url.parent.mkdir(parents=True, exist_ok=True)
        with open(self._url, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
