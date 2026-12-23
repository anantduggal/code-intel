"""Build stages share the source reader without changing the caller's view of the file."""

from pathlib import Path

import pytest

from pipeline.scan import read_file
from pipeline.source import read_source, read_source_text


def test_source_bytes_and_text_match_the_original_file(tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    for body in (b"", b"one\rtwo\r\nthree\n", "def café(): pass\r\n".encode()):
        path.write_bytes(body)
        assert read_source(path) == body
        assert read_file(tmp_path, path.name, source=True) == body
        assert read_source_text(path) == path.read_text()
    path.write_bytes(b"# \xff\r\n")
    assert read_source_text(path, encoding="utf-8", errors="replace") == "# \ufffd\n"
    with pytest.raises(UnicodeDecodeError):
        read_source_text(path, encoding="utf-8")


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
