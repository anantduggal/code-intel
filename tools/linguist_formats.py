"""Write code_intel/review/linguist.toml from github-linguist's own files, so that nobody keeps a list of lock files by hand.

    curl -O https://raw.githubusercontent.com/github-linguist/linguist/v9.8.2/lib/linguist/languages.yml   (and generated.rb)
    python tools/linguist_formats.py 9.8.2 languages.yml generated.rb > code_intel/review/linguist.toml

lock: the file names in the methods of generated.rb that are called ..._lock?, and those that languages.yml lists under formats of
"type: data" alone and that end in .lock or .sum.
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path


def data_names(languages: str) -> list[str]:
    seen: dict[str, set[str]] = defaultdict(set)
    for block in re.split(r"(?m)^(?=\S[^\n]*:\n  )", languages):
        if (kind := re.search(r"(?m)^  type: (\w+)", block)) is None:
            continue
        listed = re.search(r"(?m)^  filenames:\n((?:  - .*\n)+)", block)
        for name in re.findall(r'(?m)^  - "?([^"\n]+)"?$', listed[1]) if listed else ():
            seen[name.lower()].add(kind[1])
    return sorted(name for name, kinds in seen.items() if kinds == {"data"})


def locks(generated: str, names: list[str]) -> list[str]:
    """The names that the patterns of the ``..._lock?`` methods spell out, without what is optional in them, and the data names that
    end like one (``yarn.lock``, ``go.sum``)."""
    out = {name for name in names if name.endswith((".lock", ".sum"))}
    for body in re.findall(r"def \w*lock\?\n(.*?)\n    end", generated, re.S):
        for pattern in re.findall(r"match\(/((?:\\.|[^/\\])*)/\)", body):
            plain = re.sub(r"\(\?:\^\|\\/\)|\(\^\|\\/\)|\((?:\?:)?[^()|]*\)\?|\w\?|\$", "", pattern).replace("\\", "")
            choice = re.fullmatch(r"\(([\w|]+)\)([\w.-]+)", plain)
            found = [stem + choice[2] for stem in choice[1].split("|")] if choice else [plain]
            assert all(re.fullmatch(r"[\w.-]+", name) for name in found), pattern
            out |= {name.lower() for name in found}
    return sorted(out)


def main(version: str, languages: Path, generated: Path) -> None:
    names = data_names(languages.read_text(encoding="utf-8"))
    print("# The names of lock files, in lower case, by github-linguist (MIT), which GitHub itself goes by.")
    print("# Written by tools/linguist_formats.py, which says how; do not edit.")
    print(f'version = "{version}"\nsource = "https://github.com/github-linguist/linguist/tree/v{version}/lib/linguist"')
    print("lock = [")
    line = "   "
    for name in locks(generated.read_text(encoding="utf-8"), names):
        if len(line) + len(name) > 130:
            print(line)
            line = "   "
        line += f' "{name}",'
    print(f"{line}\n]")


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
