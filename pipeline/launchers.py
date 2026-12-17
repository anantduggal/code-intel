"""Python modules a repository runs as programs: the scripts its own launchers start.

A shell script, Makefile, Dockerfile, Procfile, justfile or CI / compose YAML that runs ``python path/to/train.py``,
``torchrun ... src/pkg/train.py`` or ``python -m pkg.train`` makes that module an entry point. Its public names are not
a library's API: other projects do not import a training script (pipeline/dead_code.py leaves such modules out of a
library's public-API roots).

Matching errs toward keeping a module's API status:

- a path of one part (``python train.py``) names only a module in the launcher's own directory;
- a longer path names every module whose path ends with it (``src/pkg/train.py`` from a subproject's directory);
- ``-m`` needs a dotted name of two or more parts: ``-m build`` runs a tool, not the repository's ``build.py``.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from pipeline.py_imports import module_keys

_SUFFIXES = (".sh", ".bash", ".zsh", ".yml", ".yaml")
_NAMES = frozenset({"Makefile", "makefile", "GNUmakefile", "Dockerfile", "Procfile", "justfile", "Justfile"})
_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", "site-packages"})
_MAX_BYTES = 256 * 1024
_MAX_FILES = 2000
_SCRIPT = re.compile(r"(?<![\w.-])((?:[\w.-]+/)*[\w-][\w.-]*\.py)\b")
_MODULE = re.compile(r"(?:^|\s)-m\s+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)")


def launched_modules(repo_path: Path, py_files: Iterable[str]) -> set[str]:
    """The repository-relative paths among *py_files* that a launcher in *repo_path* runs."""
    by_name: defaultdict[str, list[tuple[str, str, bool]]] = defaultdict(list)
    for where, ref, dotted in _refs(repo_path):
        name = ref.rsplit(".", 1)[-1] + ".py" if dotted else ref.rsplit("/", 1)[-1]
        by_name[name].append((where, ref, dotted))
    if not by_name:
        return set()
    return {f for f in py_files if any(_runs(f, *ref) for ref in by_name.get(f.rsplit("/", 1)[-1], ()))}


def _runs(file_path: str, where: str, ref: str, dotted: bool) -> bool:
    if dotted:
        return ref in module_keys(file_path)
    ref = ref.removeprefix("./")
    if "/" not in ref:
        return file_path == (f"{where}/{ref}" if where else ref)
    ref = re.sub(r"^(?:\.\./)+", "", ref)
    return "/" in ref and (file_path == ref or file_path.endswith("/" + ref))


def _refs(repo_path: Path) -> Iterator[tuple[str, str, bool]]:
    """(launcher directory relative to the repository, reference, dotted) for every script a launcher names."""
    for path in _launchers(repo_path):
        where = path.parent.relative_to(repo_path).as_posix()
        try:
            text = path.read_text("utf-8", "replace")
        except OSError:
            continue
        yield from ((where if where != "." else "", m.group(1), False) for m in _SCRIPT.finditer(text))
        yield from ((where if where != "." else "", m.group(1), True) for m in _MODULE.finditer(text))


def _launchers(repo_path: Path) -> Iterator[Path]:
    seen = 0
    for top, dirs, files in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for name in sorted(files):
            path = Path(top) / name
            if (name in _NAMES or name.endswith(_SUFFIXES)) and _small(path):
                seen += 1
                if seen > _MAX_FILES:
                    return
                yield path


def _small(path: Path) -> bool:
    try:
        return path.stat().st_size <= _MAX_BYTES
    except OSError:
        return False
