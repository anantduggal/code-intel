"""Build stages share the source reader without changing the caller's view of the file."""

from pathlib import Path

import pytest

from pipeline.scan import read_file
from pipeline.source import each_file_once, read_source, read_source_text


def test_source_bytes_and_text_match_the_original_file(tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    for body in (b"", b"one\rtwo\r\nthree\n", "def café(): pass\r\n".encode()):
        path.write_bytes(body)
        assert read_source(path) == body
        assert read_file(tmp_path, path.name, source=True) == body
        assert read_source_text(path) == path.read_text(encoding="utf-8")
    path.write_bytes(b"# \xff\r\n")
    assert read_source_text(path) == "# \ufffd\n"


def test_checked_source_read_preserves_the_repository_boundary(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"pass")
    (root / "alias.py").symlink_to(outside)
    for name in ("alias.py", "absent.py"):
        assert read_file(root, name, source=True) is None
    with pytest.raises(FileNotFoundError):
        read_source(root / "absent.py")


@pytest.mark.parametrize("line_ending", ("\n", "\r\n", "\r"))
def test_python_source_and_fingerprint_use_their_own_bytes(tmp_path: Path, line_ending: str) -> None:
    path = tmp_path / "python-command"
    raw = "#!/usr/bin/env python3\n# coding: cp1252\nname = '€'\n".replace("\n", line_ending).encode("cp1252")
    canonical = "#!/usr/bin/env python3\n# coding: utf-8\nname = '€'\n".replace("\n", line_ending).encode()
    path.write_bytes(raw)
    with each_file_once():
        parsed = read_source(path)
        assert parsed == canonical
        assert read_source(path) is parsed
        assert read_source(path, raw=True) == raw


def test_a_cookie_in_a_non_python_file_or_after_code_changes_no_bytes(tmp_path: Path) -> None:
    for filename, raw in (
        ("settings.txt", b"# coding: latin-1\nx = '\xe9'\n"),
        ("late.py", b"pass\n# coding: latin-1\nx = '\xe9'\n"),
        ("late.py", b"pass\r# coding: latin-1\rx = '\xe9'\r"),
        ("bad.py", b"# coding: cp1252\nx = '\x81'\n"),
    ):
        path = tmp_path / filename
        path.write_bytes(raw)
        assert read_source(path) == raw


def test_strict_only_and_unusable_codecs_keep_the_build_running(tmp_path: Path) -> None:
    path = tmp_path / "encoded.py"
    for codec in ("undefined", "idna", "punycode", "utf-16", "utf-16-le"):
        raw = f"# coding: {codec}\nx = 1\n".encode()
        path.write_bytes(raw)
        assert read_source(path) == raw


def test_cookie_that_decodes_an_escape_to_a_line_ending_keeps_physical_lines(tmp_path: Path) -> None:
    path = tmp_path / "encoded.py"
    raw = b"# coding: unicode_escape\ndef one():\n    return 'x\\n'\n\ndef two():\n    return one()\n"
    path.write_bytes(raw)
    assert read_source(path) == raw
