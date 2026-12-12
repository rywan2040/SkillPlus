"""Tests for portable command-line splitting."""

from converter.command_line import split_command


def test_split_command_windows_preserves_spaced_paths_and_quoted_arguments():
    command = '"C:\\Program Files\\demo.exe" check --message "hello world" --repo="owner/target"'

    assert split_command(command, windows=True) == [
        r"C:\Program Files\demo.exe",
        "check",
        "--message",
        "hello world",
        "--repo=owner/target",
    ]


def test_split_command_posix_keeps_standard_shell_semantics():
    assert split_command("demo check --message 'hello world'", windows=False) == [
        "demo",
        "check",
        "--message",
        "hello world",
    ]
