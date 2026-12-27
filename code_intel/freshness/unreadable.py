"""A file in the middle of an edit. Python itself reads none that has a syntax error; in any other language a half-written line can take
the functions below it out of the syntax tree (:mod:`code_intel.freshness.half_written`). The answers have such a file as it was when it
could be read last, and say so. A build that starts from a graph reads that text in place of the one on the disk, so that every stage sees
the same file: git has it, or the build before kept it beside its graph."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import subprocess
from collections.abc import Iterable, Mapping, Set
from pathlib import Path

from code_intel.git_settings import NO_NET, without_filters
from pipeline.file_state import (
    FOLDER,
    MISSING,
    MIXED,
    UNREAD,
    FileState,
    as_known,
    as_read,
    file_state,
    is_source,
    is_unparsed,
    unparsed,
    was_read,
)
from pipeline.fingerprint import BuildManifest, _is_python_source, changed_sources
from pipeline.languages import all_extensions, load_plugins
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.of_file import language_of, language_of_text, suffix
from pipeline.repo_files import RepoReads, noted
from pipeline.scan import Scanner
from pipeline.source import leave, parse_python, read_instead, read_source

TEXTS = "texts"  # in the folder of a graph: files as they were read, by digest, where git may not hold them so


def syntax_error(path: Path) -> int | None:
    """The line at which Python cannot read the file. None where it can, by the rule of the build (``skip_reason``)."""
    from pipeline.parser import UNPARSABLE, parse_tree, skip_reason  # the parser: only an edited Python file needs it before an answer

    try:
        # This probe must leave the build's first read of the file to the parser.
        source = read_source(path, fresh=True)
        if skip_reason(path.name, parse_tree(source)) != UNPARSABLE:
            return None
        parse_python(source)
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
    """``now`` with every edited file that cannot be read as the build of ``graph`` read it. One that none could read is an edit like any
    other: no older text answers for it, and an update takes from it what a build of the whole graph does, the names that stand in it.
    ``left`` gets them with what the answer says of each."""
    stored = manifest.read_files or {}
    result, changed = dict(now), changed_sources(stored, now)
    for path in (*changed.added, *changed.modified):
        if not is_source(now[path]) or (line := _unreadable_at(path, manifest, graph, mounted)) is None:
            continue
        before = _as_a_build_read_it(stored, path)
        left[path] = _said(path, line, before)
        if before is not None:
            result[path] = before
    left |= _never_read({path: state for path, state in result.items() if path not in left}, mounted)
    return result


def _as_a_build_read_it(states: Mapping[str, FileState], path: str) -> FileState | None:
    """The file as it was when it could be read as source. None where no build could: it is new, had a syntax error then, too, or git did
    not hold it, and what a build notes of such a one is no text that an answer has."""
    state = states.get(path)
    return state if state is not None and is_source(state) and not is_unparsed(state) else None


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

    state = _as_a_build_read_it(manifest.read_files or {}, path)
    if state is None or not isinstance(plugin, BaseLanguagePlugin) or not plugin.available():
        return None
    read = plugin.tree(path, source)
    if read is None or not read[0].root_node.has_error or (text := last_text(graph, place(path, mounted), manifest, state)) is None:
        return None
    before = plugin.tree(path, text)
    line = first_line_of_loss(before, read) if before is not None else None
    return line if line is not None and path in _edited(mounted, [path]) else None


def named(manifest: BuildManifest, graph: Path, mounted: Mapping[str, Path]) -> dict[str, str]:
    """What an answer from the ``graph`` that was just made says of the files that its build could not read."""
    states = manifest.read_files or {}
    lines = {path: line for path in manifest.as_before if (line := _unreadable_at(path, manifest, graph, mounted)) is not None}
    return _never_read(states, mounted) | {path: _said(path, line, _as_a_build_read_it(states, path)) for path, line in lines.items()}


def _never_read(states: Mapping[str, FileState], mounted: Mapping[str, Path]) -> dict[str, str]:
    """Those of the files that no build could read and that are in work: git does not hold them as they are. One that was committed with
    its error is meant so, as test data."""
    never = {path for path, state in states.items() if is_unparsed(state)}
    in_work = sorted(never & _edited(mounted, never)) if never else []
    return {path: _said(path, syntax_error(place(path, mounted)) or 1, None) for path in in_work}


def _said(path: str, line: int, before: FileState | None) -> str:
    if before is None:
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
        state = _as_a_build_read_it(manifest.read_files, path)
        if state is not None and (text := last_text(graph, place(path, mounted), manifest, state)) is not None:
            read_instead(place(path, mounted), text)
            noted().as_before[path] = state
    return left


def read_as_stored(graph: Path, manifest: BuildManifest, left: Iterable[str], mounted: Mapping[str, Path]) -> None:
    """Have every stage of this update find the *left* files as the build of ``graph`` did. The text of one is looked for when a stage reads
    it; where that is lost, the update cannot be right, and a build of the whole graph takes its place."""
    stored = manifest.read_files or {}

    def text_of(path: str, state: FileState) -> bytes:
        if (text := last_text(graph, place(path, mounted), manifest, state)) is None:
            raise TextIsLost(f"What the last build read of {path} is not kept, and the file is another one now")
        return text

    for path in left:
        if path in manifest.looked_for.folders:
            continue
        state = stored.get(path)
        if state is None or as_read(state) in (MISSING, FOLDER, UNREAD):
            leave(place(path, mounted), None, listed=False)
        else:
            leave(place(path, mounted), functools.cache(functools.partial(text_of, path, state)), listed=is_source(state))


class TextIsLost(RuntimeError):
    pass


def not_readable_now(manifest: BuildManifest, graph: Path, files: Iterable[str], mounted: Mapping[str, Path]) -> dict[str, str]:
    """Those of the ``files`` that cannot be read as they are on the disk, with what an answer from the ``graph`` says of each."""
    left, now, stored = dict[str, str](), dict[str, FileState](), manifest.read_files or {}
    for path in files:
        before, file = stored.get(path), place(path, mounted)
        before = (
            before if before is not None and is_source(before) else None
        )  # what is noted of one that git did not hold names no language
        language = "" if suffix(path) else language_of(file.parent, load_plugins())(file.name) or ""
        if not (_is_python_source(path, language) if before is None else before.language == language):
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
        commits = [commit for commit in (manifest.be_commit_sha, manifest.texts_of, *manifest.commits.values()) if commit]
        held = (_of_git(file, commit) for commit in dict.fromkeys(commits))
        texts = (text for each in held for text in (each, each.replace(b"\n", b"\r\n")))  # git can hold it with other line ends (autocrlf)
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
    return {**states, **noted().as_before}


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


def keep_texts(graph: Path, manifest: BuildManifest, folders: Mapping[str, tuple[Path, Scanner]], anew: Set[str] | None = None) -> None:
    """Keep the text of each file that git may not hold as this build read it: the next build may need it. ``anew``: the files that
    an update read; a build of the whole graph asks git. A file that was read as before may be in no commit that anybody looks at later.
    ``folders``: each repository by the beginning that its files have in the graph, with what listed them. Code stands in the graph anyway;
    settings can hold a key: of these only what a question can have to leave, so none where it waits for every change, and nothing that the
    user hides from git."""
    from code_intel.freshness.current import waited_for  # here: that module takes from this one

    states, looked_for = manifest.read_files or {}, manifest.looked_for
    waits_for_all = waited_for(manifest) is None
    texts, endings, mounted = graph / TEXTS, tuple(all_extensions()), {mount: root for mount, (root, _) in folders.items()}
    hidden = {mount + name for mount, (root, scanner) in folders.items() for name in _hidden(root, scanner)}

    def is_code(path: str) -> bool:
        return bool(states[path].language) or path.endswith(endings)

    for path in {*(_edited(mounted) if anew is None else anew), *noted().as_before} & states.keys():
        state = states[path]
        if is_unparsed(state) or as_read(state) in (UNREAD, MIXED, MISSING, FOLDER) or was_read(state, ignored=True):
            continue
        file = place(path, mounted)
        if not is_code(path) and (
            waits_for_all or path in hidden or file.is_symlink() or not (looked_for.reads_for_all(path) and may_be_left(path, looked_for))
        ):
            continue
        digest = as_read(state).sha256
        with contextlib.suppress(OSError):
            if hashlib.sha256(text := read_source(file, raw=True)).hexdigest() == digest:
                texts.mkdir(exist_ok=True)
                with open(texts / digest, "wb", opener=functools.partial(os.open, mode=0o600)) as copy:
                    copy.write(text)
    current = {as_read(state).sha256 for path, state in states.items() if is_code(path) or not (waits_for_all or path in hidden)}
    for kept in texts.iterdir() if texts.is_dir() else ():
        if kept.name not in current:
            kept.unlink()


def may_be_left(path: str, looked_for: RepoReads) -> bool:
    """Whether a question can leave an edit of this file, which is no source, to the next build, by :func:`~code_intel.freshness.current.waits_for`:
    it decides where imports lead, or a language asked for it whose update takes long."""
    return looked_for.links.reads(path) or looked_for.python.reads(path) or asked_by_a_slow_one(path, looked_for)


def asked_by_a_slow_one(path: str, looked_for: RepoReads) -> bool:
    slow = {plugin.id for plugin in load_plugins() if not plugin.quick_update}
    return any(notes.asks_whether_exists(path) for language, notes in looked_for.languages.items() if language in slow)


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
