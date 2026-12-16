import pytest

from pipeline.file_walker import count_lines


@pytest.mark.parametrize("payload", [
    b"", b"abc", b"\n", b"\r", b"\r\n", b"\r\n\r\n\n\rabc", b"\xff\n\r\xfe",
    b"a" * (256 * 1024 - 1) + b"\r\nb",
])
def test_line_count_matches_text_iteration(tmp_path, payload):
    source = tmp_path / "source"
    source.write_bytes(payload)
    with source.open(errors="replace") as stream:
        assert count_lines(source) == sum(1 for _ in stream)
