"""A Python file in the middle of an edit: it has a syntax error, and what stands in it has no meaning yet. The answers have it as it was
when Python could read it last, and say so. A build for a question reads that text in place of the one on the disk, so that every stage
sees the same file: git has it, or the build before kept it beside its graph."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import os
import subprocess
from collections.abc import Mapping, Set
from pathlib import Path

from pipeline.file_state import FileState, as_known, as_read, file_state, is_source, is_unparsed, unparsed
from pipeline.fingerprint import BuildManifest, changed_sources
from pipeline.repo_files import noted
from pipeline.scan import Scanner
from pipeline.source import read_instead, read_source

TEXTS = "texts"  # in the folder of a graph: Python files as they were read, by digest, where git does not hold them so


def syntax_error(path: Path) -> int | None:
    """The line at which Python cannot read the file. None where it can, by the rule of the build (``skip_reason``)."""
    from pipeline.parser import UNPARSABLE, parse_tree, skip_reason  # the parser: only an edited Python file needs it before an answer

    try:
        source = path.read_bytes()
        if skip_reason(path.name, parse_tree(source)) != UNPARSABLE:
            return None
        ast.parse(source)
    except OSError:
        return None
    except SyntaxError as exc:
        return exc.lineno or 1
    except ValueError:  # a null character
        pass
    return 1


def place(path: str, mounted: Mapping[str, Path]) -> Path:
    """Where the file of a graph path lies. ``mounted``: each repository by the beginning that its files have in the graph."""
    mount = max((mount for mount in mounted if path.startswith(mount)), key=len)
    return mounted[mount] / path.removeprefix(mount)


def without_what_cannot_be_read(
    stored: Mapping[str, FileState], now: Mapping[str, FileState], mounted: Mapping[str, Path], left: dict[str, str]
) -> dict[str, FileState]:
    """``now`` with every edited Python file that has a syntax error as the stored build read it, or not at all where none could. ``left``
    gets them with what the answer says of each."""
    result, changed = dict(now), changed_sources(stored, now)
    for path in (*changed.added, *changed.modified):
        if not (path.endswith(".py") and is_source(now[path])) or (line := syntax_error(place(path, mounted))) is None:
            continue
        before = stored.get(path)
        left[path] = _said(path, line, before)
        if before is None:
            del result[path]
        else:
            result[path] = before
    left |= _never_read({path: state for path, state in result.items() if path not in left}, mounted)
    return result


def named(manifest: BuildManifest, mounted: Mapping[str, Path]) -> dict[str, str]:
    """What an answer from the graph that was just made says of the files that its build could not read."""
    states = manifest.read_files or {}
    lines = {path: line for path in manifest.as_before if (line := syntax_error(place(path, mounted))) is not None}
    return _never_read(states, mounted) | {path: _said(path, line, states.get(path)) for path, line in lines.items()}


def _never_read(states: Mapping[str, FileState], mounted: Mapping[str, Path]) -> dict[str, str]:
    """Those of the files that no build could read and that are in work: git does not hold them as they are. One that was committed with
    its error is meant so, as test data."""
    never = {path for path, state in states.items() if is_unparsed(state)}
    in_work = sorted(never & _edited(mounted)) if never else []
    return {path: _said(path, syntax_error(place(path, mounted)) or 1, None) for path in in_work}


def _said(path: str, line: int, before: FileState | None) -> str:
    if before is None or is_unparsed(before):
        return f"{path} cannot be read, line {line} has a syntax error: nothing of it is in the answer, nor what it calls."
    as_it_was = "the answer has it as it was before that, with the line numbers of then."
    return f"{path} cannot be read now, line {line} has a syntax error: {as_it_was}"


def read_as_before(graph: Path, scanner: Scanner, mounted: Mapping[str, Path]) -> None:
    """Have this build read the last text of each file that cannot be read now and could be when the graph in the folder ``graph`` was
    built."""
    manifest = BuildManifest.load(graph)
    if manifest is None or manifest.read_files is None:
        return
    left, now = dict[str, str](), dict[str, FileState]()
    for path in (mount + name for mount, root in mounted.items() for name in scanner.files(root) if name.endswith(".py")):
        before = manifest.read_files.get(path)
        if (state := file_state(place(path, mounted), as_read(before))) is not None:
            now[path] = as_known(state, before)
    without_what_cannot_be_read(manifest.read_files, now, mounted, left)
    for path in left:
        state = manifest.read_files.get(path)
        if state is None:
            noted().as_before[path] = None
        elif is_unparsed(state):
            noted().as_before[path] = state
        elif (text := _last_text(graph, place(path, mounted), manifest, state)) is not None:
            read_instead(place(path, mounted), text)
            noted().as_before[path] = state


def _last_text(graph: Path, file: Path, manifest: BuildManifest, state: FileState) -> bytes | None:
    digest = as_read(state).sha256
    try:
        text = (graph / TEXTS / digest).read_bytes()
    except OSError:
        commits = [commit for commit in (manifest.be_commit_sha, *manifest.commits.values()) if commit]
        texts = (_of_git(file, commit) for commit in dict.fromkeys(commits))
        return next((text for text in texts if hashlib.sha256(text).hexdigest() == digest), None)
    return text if hashlib.sha256(text).hexdigest() == digest else None


def _of_git(file: Path, commit: str) -> bytes:
    return subprocess.run(["git", "show", f"{commit}:./{file.name}"], cwd=file.parent, capture_output=True, check=False).stdout


def as_noted(states: dict[str, FileState], mounted: Mapping[str, Path]) -> dict[str, FileState]:
    """What the manifest says of each file: what the build read, which need not be what is on the disk."""
    notes = noted()
    result = {path: unparsed(state) if place(path, mounted) in notes.unparsed else state for path, state in states.items()}
    for path, state in notes.as_before.items():
        if state is not None:
            result[path] = state
        else:
            result.pop(path, None)
    return result


def keep_texts(graph: Path, states: Mapping[str, FileState], mounted: Mapping[str, Path], anew: Set[str] | None = None) -> None:
    """Keep the text of each Python file that git may not hold as this build read it: the next build may need it. ``anew``: the files that
    an update read; a build of the whole graph asks git. A file that was read as before may be in no commit that anybody looks at later."""
    texts, current = graph / TEXTS, {state.sha256 for state in states.values()}
    for path in {*(_edited(mounted) if anew is None else anew), *noted().as_before}:
        state = states.get(path)
        if state is None or not path.endswith(".py") or not is_source(state) or is_unparsed(state):
            continue
        with contextlib.suppress(OSError):
            text = read_source(place(path, mounted))
            if hashlib.sha256(text).hexdigest() == state.sha256:
                texts.mkdir(exist_ok=True)
                (texts / state.sha256).write_bytes(text)
    for file in texts.iterdir() if texts.is_dir() else ():
        if file.name not in current:
            file.unlink()


def _edited(mounted: Mapping[str, Path]) -> set[str]:
    """The Python files that differ from the last commit of their repository, by graph path."""
    command, found = ["git", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--", "*.py"], set[str]()
    for mount, root in mounted.items():
        said = subprocess.run(command, cwd=root, capture_output=True, check=False).stdout
        base = root.resolve()
        top = next((folder for folder in (base, *base.parents) if (folder / ".git").exists()), base)
        within = f"{base.relative_to(top).as_posix()}/" if base != top else ""  # git names them from the top
        found |= {mount + line[3:].removeprefix(within) for line in os.fsdecode(said).split("\0") if line}
    return found
