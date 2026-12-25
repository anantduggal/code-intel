"""A file in the middle of an edit. Python itself reads none that has a syntax error; in any other language a half-written line can take
the functions below it out of the syntax tree (:mod:`code_intel.freshness.half_written`). The answers have such a file as it was when it
could be read last, and say so. A build that starts from a graph reads that text in place of the one on the disk, so that every stage sees
the same file: git has it, or the build before kept it beside its graph."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import os
import subprocess
from collections.abc import Iterable, Mapping, Set
from pathlib import Path

from code_intel.git_settings import NO_NET, without_filters
from pipeline.file_state import FileState, as_known, as_read, file_state, is_source, is_unparsed, unparsed
from pipeline.fingerprint import BuildManifest, _is_python_source, changed_sources
from pipeline.languages import all_extensions, load_plugins
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.of_file import language_of, language_of_text, suffix
from pipeline.repo_files import noted
from pipeline.scan import Scanner
from pipeline.source import read_instead, read_source

TEXTS = "texts"  # in the folder of a graph: files as they were read, by digest, where git may not hold them so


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
    """Where the file of a graph path lies. ``mounted``: each repository by the beginning that its files have in the graph. A folder outside
    of all of them, as of a Go module that was downloaded, has a whole path."""
    if os.path.isabs(path):
        return Path(path)
    mount = max((mount for mount in mounted if path.startswith(mount)), key=len)
    return mounted[mount] / path.removeprefix(mount)


def without_what_cannot_be_read(
    manifest: BuildManifest, graph: Path, now: Mapping[str, FileState], mounted: Mapping[str, Path], left: dict[str, str]
) -> dict[str, FileState]:
    """``now`` with every edited file that cannot be read as the build of ``graph`` read it, or not at all where none could. ``left`` gets
    them with what the answer says of each."""
    stored = manifest.read_files or {}
    result, changed = dict(now), changed_sources(stored, now)
    for path in (*changed.added, *changed.modified):
        before = stored.get(path)
        if not is_source(now[path]) or (line := _unreadable_at(path, manifest, graph, mounted)) is None:
            continue
        left[path] = _said(path, line, before)
        if before is None:
            del result[path]
        else:
            result[path] = before
    left |= _never_read({path: state for path, state in result.items() if path not in left}, mounted)
    return result


def _unreadable_at(path: str, manifest: BuildManifest, graph: Path, mounted: Mapping[str, Path]) -> int | None:
    """The line at which the file on the disk cannot be read, by the rule of its language. A file that git holds as it is, is meant so."""
    try:
        source = place(path, mounted).read_bytes()
    except OSError:
        return None
    language = language_of_text(path, source)
    plugin = next((p for p in load_plugins() if p.owns(path) or p.id == language), None)
    if plugin is not None and plugin.id == "python":
        return syntax_error(place(path, mounted))
    from code_intel.freshness.half_written import first_line_of_loss  # tree-sitter: only an edited file needs it before an answer

    state = (manifest.read_files or {}).get(path)
    if state is None or not isinstance(plugin, BaseLanguagePlugin) or not plugin.available():
        return None
    tree = plugin.tree(path, source)
    if tree is None or not tree.root_node.has_error or (text := last_text(graph, place(path, mounted), manifest, state)) is None:
        return None
    before = plugin.tree(path, text)
    line = first_line_of_loss((before, text), (tree, source)) if before is not None else None
    return line if line is not None and path in _edited(mounted, [path]) else None


def named(manifest: BuildManifest, graph: Path, mounted: Mapping[str, Path]) -> dict[str, str]:
    """What an answer from the ``graph`` that was just made says of the files that its build could not read."""
    states = manifest.read_files or {}
    lines = {path: line for path in manifest.as_before if (line := _unreadable_at(path, manifest, graph, mounted)) is not None}
    return _never_read(states, mounted) | {path: _said(path, line, states.get(path)) for path, line in lines.items()}


def _never_read(states: Mapping[str, FileState], mounted: Mapping[str, Path]) -> dict[str, str]:
    """Those of the files that no build could read and that are in work: git does not hold them as they are. One that was committed with
    its error is meant so, as test data."""
    never = {path for path, state in states.items() if is_unparsed(state)}
    in_work = sorted(never & _edited(mounted, never)) if never else []
    return {path: _said(path, syntax_error(place(path, mounted)) or 1, None) for path in in_work}


def _said(path: str, line: int, before: FileState | None) -> str:
    if before is None or is_unparsed(before):
        return f"{path} cannot be read, line {line} has a syntax error: nothing of it is in the answer, nor what it calls."
    as_it_was = "the answer has it as it was before that, with the line numbers of then."
    return f"{path} cannot be read now, line {line} has a syntax error: {as_it_was}"


def read_as_before(graph: Path, scanner: Scanner, mounted: Mapping[str, Path]) -> dict[str, str]:
    """Have this build read the last text of each file that cannot be read now and could be when ``graph`` was built. Returns what there
    is to say of each."""
    manifest = BuildManifest.load(graph)
    if manifest is None or manifest.read_files is None:
        return {}
    left = not_readable_now(manifest, graph, (mount + name for mount, root in mounted.items() for name in scanner.files(root)), mounted)
    for path in left:
        state = manifest.read_files.get(path)
        if state is None:
            noted().as_before[path] = None
        elif is_unparsed(state):
            noted().as_before[path] = state
        elif (text := last_text(graph, place(path, mounted), manifest, state)) is not None:
            read_instead(place(path, mounted), text)
            noted().as_before[path] = state
    return left


def not_readable_now(manifest: BuildManifest, graph: Path, files: Iterable[str], mounted: Mapping[str, Path]) -> dict[str, str]:
    """Those of the ``files`` that cannot be read as they are on the disk, with what an answer from the ``graph`` says of each."""
    left, now, stored = dict[str, str](), dict[str, FileState](), manifest.read_files or {}
    for path in files:
        before, file = stored.get(path), place(path, mounted)
        language = "" if suffix(path) else language_of(file.parent, load_plugins())(file.name) or ""
        if not (_is_python_source(path, language) if before is None else is_source(before) and before.language == language):
            continue
        if (state := file_state(file, as_read(before))) is not None:
            now[path] = as_known(state._replace(language=language), before)
    without_what_cannot_be_read(manifest, graph, now, mounted, left)
    return left


def last_text(graph: Path, file: Path, manifest: BuildManifest, state: FileState) -> bytes | None:
    """What the build of ``graph`` read of a file, by its ``state`` there; None where nobody has it any more."""
    digest = as_read(state).sha256
    try:
        text = (graph / TEXTS / digest).read_bytes()
    except OSError:
        commits = [commit for commit in (manifest.be_commit_sha, *manifest.commits.values()) if commit]
        texts = (_of_git(file, commit) for commit in dict.fromkeys(commits))
        return next((text for text in texts if hashlib.sha256(text).hexdigest() == digest), None)
    return text if hashlib.sha256(text).hexdigest() == digest else None


def _of_git(file: Path, commit: str) -> bytes:
    asked = ["git", "show", f"{commit}:./{file.name}"]
    return subprocess.run(asked, cwd=file.parent, env={**os.environ, **NO_NET}, capture_output=True, check=False).stdout


def as_noted(states: dict[str, FileState], mounted: Mapping[str, Path]) -> dict[str, FileState]:
    """What the manifest says of each file: what the build read, which need not be what is on the disk."""
    notes = noted()
    return as_read_here({path: unparsed(state) if place(path, mounted) in notes.unparsed else state for path, state in states.items()})


def as_read_here(states: Mapping[str, FileState]) -> dict[str, FileState]:
    """``states`` with the files that this build reads as an earlier one did (:func:`read_as_before`)."""
    before = noted().as_before
    return {path: state for path, state in states.items() if path not in before} | {path: s for path, s in before.items() if s is not None}


def read_hidden(
    states: Mapping[str, FileState],
    mounted: Mapping[str, tuple[Path, Scanner]],
    before: BuildManifest | None,
    update: bool = False,
) -> list[str]:
    """The files that were hidden from git when their text in ``states`` was read. ``mounted``: each folder, with what listed its files.
    An *update* read those whose text is another one than in the build ``before``, a settings file as well as code. Of the others, and of one
    that this build has as it was, that build says it."""
    now = {mount + name for mount, (root, scanner) in mounted.items() for name in _hidden(root, scanner)}
    of_then = set(states) if before is None or before.read_hidden is None else set(before.read_hidden)
    stored = (before.read_files if before is not None else None) or {}

    def is_as_stored(path: str) -> bool:
        return path in stored and as_read(stored[path]).sha256 == as_read(states[path]).sha256

    def hidden(path: str) -> bool:
        return path in (of_then if path in noted().as_before or (update and is_as_stored(path)) else now)

    return sorted(filter(hidden, states))


def _hidden(root: Path, scanner: Scanner) -> Set[str]:
    try:
        return {name for name in scanner.hidden(root) if (root / name).is_file()}  # one that a sparse checkout leaves out is not there
    except (OSError, subprocess.CalledProcessError):  # no repository, or no git: nothing is hidden from it
        return frozenset()


def keep_texts(graph: Path, states: Mapping[str, FileState], mounted: Mapping[str, Path], anew: Set[str] | None = None) -> None:
    """Keep the text of each file that git may not hold as this build read it: the next build may need it. ``anew``: the files that
    an update read; a build of the whole graph asks git. A file that was read as before may be in no commit that anybody looks at later."""
    texts, current, endings = graph / TEXTS, {state.sha256 for state in states.values()}, tuple(all_extensions())
    for path in {*(_edited(mounted) if anew is None else anew), *noted().as_before}:
        state = states.get(path)
        if state is None or not (state.language or path.endswith(endings)) or not is_source(state) or is_unparsed(state):
            continue
        with contextlib.suppress(OSError):
            text = read_source(place(path, mounted))
            if hashlib.sha256(text).hexdigest() == state.sha256:
                texts.mkdir(exist_ok=True)
                (texts / state.sha256).write_bytes(text)
    for file in texts.iterdir() if texts.is_dir() else ():
        if file.name not in current:
            file.unlink()


def _edited(mounted: Mapping[str, Path], paths: Iterable[str] = ()) -> set[str]:
    """The files that differ from the last commit of their repository, by graph path; of these ``paths``, where there are any."""
    command, found = (
        ["git", "--literal-pathspecs", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--"],
        set[str](),
    )
    asked = [str(place(path, mounted)) for path in paths]
    for mount, root in mounted.items():
        here = [path for path in asked if Path(path).is_relative_to(root)]
        if asked and not here:
            continue
        said = subprocess.run([*command, *here], cwd=root, env=without_filters(root), capture_output=True, check=False).stdout
        base = root.resolve()
        top = next((folder for folder in (base, *base.parents) if (folder / ".git").exists()), base)
        within = f"{base.relative_to(top).as_posix()}/" if base != top else ""  # git names them from the top
        found |= {mount + line[3:].removeprefix(within) for line in os.fsdecode(said).split("\0") if line}
    return found
