"""Python modules a repository runs as programs: the scripts its own launchers start.

A tracked shell script, Makefile, Dockerfile, Procfile, justfile or CI / compose YAML that runs ``python
path/to/train.py`` or ``torchrun ... src/pkg/train.py`` makes that module an entry point. Its public names are not a
library's API: other projects do not import a training script (pipeline/dead_code.py leaves such modules out of a
library's public-API roots).

Matching errs toward keeping a module's API status:

- only the script a runner starts counts: the first ``.py`` argument of ``python`` (before any ``-m`` or ``-c``),
  ``torchrun``, ``deepspeed`` or ``accelerate launch``. A path a linter, a coverage setting or a ``COPY`` line names
  is not a launch, and neither is a commented-out command;
- ``python -m pkg.mod`` is not a launch either: it is how a library module with a ``__main__`` block runs, and a
  dotted name cannot tell the repository's ``http/server.py`` from the standard library's ``http.server``;
- a path of one part (``python train.py``) names only a module in the launcher's own directory; a longer path names
  every module whose path ends with it (``src/pkg/train.py`` from a subproject's directory).
"""

from __future__ import annotations

import re
import stat
import subprocess
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from pipeline import repo_files
from pipeline.scan import tracked_files

_SUFFIXES = (".sh", ".bash", ".zsh", ".yml", ".yaml")
_NAMES = frozenset({"Makefile", "makefile", "GNUmakefile", "Dockerfile", "Procfile", "justfile", "Justfile"})
_MAX_BYTES = 256 * 1024
_MAX_FILES = 2000
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?w?")
_LAUNCHERS = frozenset({"torchrun", "deepspeed"})
_COMMENT = re.compile(r"(?:^|\s)#.*$", re.MULTILINE)
_SEGMENT = re.compile(r"&&|\|\||[;|`]|\$\(")
_TOKEN = re.compile(r"[^\s\"',\[\]()]+")
_OPTION_VALUE = re.compile(r"[\w.:,+@${}-]+")  # ``8``, ``localhost:29500``, ``${NUM_GPUS}``: no ``/``


def launched_modules(repo_path: Path, py_files: Iterable[str]) -> set[str]:
    """The repository-relative paths among *py_files* that a launcher tracked in *repo_path* runs."""
    by_name: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for where, ref in _refs(repo_path):
        by_name[ref.rsplit("/", 1)[-1]].append((where, ref))
    if not by_name:
        return set()
    return {f for f in py_files if any(_runs(f, *ref) for ref in by_name.get(f.rsplit("/", 1)[-1], ()))}


def _runs(file_path: str, where: str, ref: str) -> bool:
    ref = ref.removeprefix("./")
    if "/" not in ref:
        return file_path == (f"{where}/{ref}" if where else ref)
    ref = re.sub(r"^(?:\.\./)+", "", ref)
    return "/" in ref and (file_path == ref or file_path.endswith("/" + ref))


def _refs(repo_path: Path) -> Iterator[tuple[str, str]]:
    """(launcher directory relative to the repository, script path) for every script a launcher starts."""
    for rel in _launchers(repo_path):
        where = rel.rsplit("/", 1)[0] if "/" in rel else ""
        for command in _commands(_read(repo_path, repo_path / rel)):
            script = _script(_TOKEN.findall(command))
            if script:
                yield where, script


def _commands(text: str) -> Iterator[str]:
    """Each command of *text* that can name a script: continuation lines joined, comments dropped, split at ``&&``, ``;``, ``|``
    and the like."""
    for line in text.replace("\\\r\n", " ").replace("\\\n", " ").split("\n"):
        if ".py" in line:  # hardly any: the others are not taken apart
            for part in _COMMENT.sub("", line).splitlines():
                yield from _SEGMENT.split(part)


def _script(tokens: list[str]) -> str | None:
    """The script a command's runner starts, or None."""
    for i, token in enumerate(tokens):
        name = token.rsplit("/", 1)[-1]
        if _PYTHON.fullmatch(name):
            return _python_script(tokens[i + 1 :])
        if name in _LAUNCHERS:
            return _launcher_script(tokens[i + 1 :])
        if name == "accelerate" and tokens[i + 1 : i + 2] == ["launch"]:
            return _launcher_script(tokens[i + 2 :])
    return None


def _python_script(args: list[str]) -> str | None:
    """``python [options] x.py``: the first argument that is not an option, if it is a script. ``-m`` and ``-c``,
    written apart or attached (``-mpytest``), run no script file."""
    for arg in args:
        if arg.startswith(("-m", "-c")):
            return None
        if not arg.startswith("-"):
            return arg if arg.endswith(".py") else None
    return None


def _launcher_script(args: list[str]) -> str | None:
    """``torchrun [options] x.py``: the first argument that is neither an option nor a plain option value (``8`` in
    ``--nproc_per_node 8``; ``${NUM_GPUS}`` in ``--nproc_per_node="${NUM_GPUS}"``, which quoting splits off), if it
    is a script. Arguments after it are the script's own (``--data x.py``), and ``-m`` / ``--module`` /
    ``--no_python`` run no script file."""
    after_option = False
    for arg in args:
        if arg in ("--module", "--no_python") or (arg.startswith("-m") and not arg.startswith("--")):
            return None
        if arg.startswith("-"):
            after_option = "=" not in arg or arg.endswith("=")
            continue
        if arg.endswith(".py"):
            return arg
        if not (after_option and _OPTION_VALUE.fullmatch(arg)):
            return None
        after_option = False
    return None


def _launchers(repo_path: Path) -> list[str]:
    """Tracked launcher files, at most _MAX_FILES of them; none outside a git repository."""
    try:
        names = tracked_files(repo_path)
    except (OSError, subprocess.CalledProcessError):
        return []
    repo_files.look_for(*_NAMES, endings=_SUFFIXES)
    return [f for f in names if f.rsplit("/", 1)[-1] in _NAMES or f.endswith(_SUFFIXES)][:_MAX_FILES]


def _read(root: Path, path: Path) -> str:
    """The text of a regular file of at most _MAX_BYTES (not a link, a FIFO or a device), else ""."""
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
            return ""
        return repo_files.read_text(root, path, errors="replace")
    except OSError:
        repo_files.is_file(root, path)  # noted: git lists it, and it may be gone
        return ""
