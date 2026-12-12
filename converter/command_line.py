"""Command-line splitting without losing Windows path backslashes."""

from __future__ import annotations

import os
import shlex


def _unquote_token(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    if "=" in token:
        key, value = token.split("=", 1)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            return key + "=" + value[1:-1]
    return token


def split_command(command: str, windows: bool | None = None) -> list[str]:
    """Split a command string into argv.

    POSIX uses the standard shell lexer. Windows keeps backslashes literally
    (so `C:\\Program Files\\demo.exe` is not corrupted) and removes only the
    grouping quotes that `shlex(posix=False)` preserves.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return shlex.split(command, posix=True)
    return [_unquote_token(token) for token in shlex.split(command, posix=False)]
