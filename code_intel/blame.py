"""Line owners in Git's porcelain blame output."""

from __future__ import annotations

import re


def porcelain_owners(output: bytes | str) -> list[tuple[str, int]]:
    """Only the header has a commit and a final line number. Author names and source bytes need no decoding."""
    data = output.encode() if isinstance(output, str) else output
    return [(m[1].decode("ascii"), int(m[2])) for m in re.finditer(rb"^([0-9a-f]{40}) \d+ (\d+)", data, re.MULTILINE)]
