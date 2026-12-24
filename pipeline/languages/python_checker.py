"""Python's answers for :mod:`pipeline.checker`, from two reports of pyrefly: where each name leads (``--report-scip``, an index
in the SCIP format) and what each call can run (``--report-pysa``).

Pyrefly reads the project's files and its own copy of the types of the standard library. It is given settings of ours and none of
the project's: those can name an interpreter, which it would start.
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.checker import Answers, Declaration, Span, native_program
from pipeline.repo_files import noted
from pipeline.source import read_source

logger = logging.getLogger(__name__)

_SETTINGS = """project-excludes = []
disable-project-excludes-heuristics = true
skip-interpreter-query = true
check-unannotated-defs = true
infer-return-types = "checked"
"""
_SECONDS = 300
_INDEX_OF_CALLS = "pyrefly.pysa.json"
_PROJECT = "code-intel-asks"  # what the index calls the project, whatever name its own settings give it
#: SCIP: the fields of Index, Document and Occurrence that are read, and the role of a definition (scip.proto).
_DOCUMENTS, _PATH, _OCCURRENCES, _SYMBOLS, _RANGE, _SYMBOL, _ROLES, _DEFINITION = 2, 1, 2, 3, 1, 2, 3, 1
#: The lines of a file that say what its classes are made of and which names it takes from others.
_HEADERS = re.compile(rb"^[ \t]*(?:class\b[^:]*(?::|$)|(?:from|import)\b[^(\n]*(?:\([^)]*\))?|__all__\b.*)", re.MULTILINE)


@dataclass
class PythonAnswers(Answers):
    """With what each call can run, and two digests for each file that was asked: of what it declares, the types that pyrefly
    infers included, and of where its names and calls lead."""

    calls: Mapping[tuple[str, Span], Sequence[Declaration]] = field(default_factory=dict)
    digests: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    project: frozenset[str] = frozenset()  # all files of the project, where it was asked of all

    def called(self, file: str, span: Span) -> Sequence[Declaration] | None:
        return self.calls.get((file, span))


def ask(root: Path, files: Iterable[str], project: Iterable[str] = ()) -> PythonAnswers | None:
    """What pyrefly says of the names in ``files``; None when it is not installed or gives no index. ``project``: all files, when
    these are only some: the answers are those of a run over all, and it reads no more than they need."""
    program = native_program("python")
    paths = sorted(path for path in files if _is_text(path))
    if program is None or noted().as_before:  # it reads the disk, and this build reads another text of these files
        return None
    if not paths:
        return PythonAnswers()
    root = root.resolve()  # pyrefly names the files by their real place, also in a project that was opened through a link
    known = {*paths, *project}
    roots = search_path(sorted(known))
    with tempfile.TemporaryDirectory(prefix="code-intel-checker-") as folder:
        lists = {
            "search-path": [str(root / place) for place in roots],
            "site-package-path": [folder],  # not what happens to be installed beside code-intel
            "project-includes": [glob.escape(str(root / path)) for path in paths],
        }
        # Not on the command line: that holds only so much, and a file can be named like an option.
        settings = _SETTINGS + "".join(f"{key} = {_toml(places)}\n" for key, places in lists.items())
        Path(folder, "pyrefly.toml").write_text(settings, encoding="utf-8")
        command = [str(program), "check", "--config", str(Path(folder, "pyrefly.toml")), "--output-format", "omit-errors"]
        # Two runs, as one gives only one report: the names with their types, and what each call can run.
        names, calls = Path(folder, "names.scip"), Path(folder, "calls")
        reports = (
            ["--report-scip", str(names), "--report-scip-project-name", _PROJECT, "--report-scip-project-version", "0"],
            ["--report-pysa", str(calls), "--report-pysa-format", "json"],
        )
        environment, quiet = {"HOME": folder, "PATH": folder}, subprocess.DEVNULL
        runs = []
        try:
            for report in reports:
                runs.append(subprocess.Popen([*command, *report], cwd=root, env=environment, stdin=quiet, stdout=quiet, stderr=quiet))
            for run in runs:
                run.wait(timeout=_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as error:
            logger.warning("pyrefly gave no answer (%s); calls are resolved without it", type(error).__name__)
            return None
        finally:
            for run in runs:
                run.kill()
                run.wait()
        ends = [run.returncode for run in runs]
        if min(ends) < 0 or not names.exists() or not (calls / _INDEX_OF_CALLS).exists():  # below 0: ended from outside, by its number
            logger.warning("pyrefly gave no report (exit %s); calls are resolved without it", ends)
            return None
        try:
            report = _Report(calls, root)
            answers = _read(names.read_bytes(), root, _Modules(roots, known), report.calls(set(paths)))
            if missing := {*paths} & {*report.files.values()} - answers.digests.keys():
                raise ValueError(f"its index of names has nothing of {len(missing)} files that its calls name")
        except (OSError, ValueError, LookupError) as error:  # written in part: a full disk, or not enough memory
            logger.warning("pyrefly's report is not whole (exit %s, %s); calls are resolved without it", ends, error)
            return None
        return answers


def _is_text(path: str) -> bool:
    """Whether a file can be named in our settings: a name that is no UTF-8 cannot, its links are made by our own rules."""
    try:
        path.encode()
    except UnicodeEncodeError:
        return False
    return True


def _toml(texts: list[str]) -> str:
    """JSON's strings are TOML's, but for one character that TOML wants written out."""
    return json.dumps(texts, ensure_ascii=False).replace("\x7f", "\\u007f")


def ask_ahead(graph: KnowledgeGraph, root: Path, there: set[str], gone: set[str]) -> PythonAnswers | None:
    """For an update of a graph that has no answers, as pyrefly gave none when it was made: what it says now of every Python file, with those
    that have come or changed since (``there``), without those that are ``gone``. None again: a full build would get no more."""
    project = frozenset((_python_files(graph) | {path for path in there if path.endswith(".py")}) - gone)
    answers = ask(root, project)
    return None if answers is None else replace(answers, project=project)


def ask_project(graph: KnowledgeGraph, root: Path, said: Answers | None = None) -> PythonAnswers | None:
    """For a full build: what pyrefly says of every Python file, or has ``said`` of these files a moment ago (:func:`ask_ahead`)."""
    files = _python_files(graph)
    answers = said if isinstance(said, PythonAnswers) and said.project == files else ask(root, files)
    if answers is not None:
        for path, digests in answers.digests.items():
            graph.set_checked(path, digests)
    return answers


def ask_again(graph: KnowledgeGraph, root: Path, files: set[str]) -> tuple[PythonAnswers | None, set[str]]:
    """For an update that resolves ``files`` again: the answers, and the other files whose names lead elsewhere now. When what a
    file declares is as it was, no other file can see the change; else every file that imports it at any depth is asked, too: one
    in between can pass the change on though its own text says nothing of it. Where pyrefly gave no answer now, no file keeps what
    it said before; and where it gave none then, all are asked now."""
    project, before = _python_files(graph), dict(graph.checked())
    gone = before.keys() - project
    answers = ask(root, files, project)
    if answers is None:
        return None, _forget(graph) & project - files
    moved = gone | {path for path in files if before.get(path, ("", ""))[0] != answers.digests.get(path, ("", ""))[0]}
    others = ((_importers(graph, moved) if moved else set()) | (project - before.keys())) - files
    if others:
        answers = ask(root, files | others, project)
        if answers is None:
            return None, _forget(graph) & project - files
    for path in gone:
        graph.set_checked(path, None)
    for path, digests in answers.digests.items():
        graph.set_checked(path, digests)
    return answers, {path for path in others if before.get(path, ("", ""))[1] != answers.digests.get(path, ("", ""))[1]}


def _forget(graph: KnowledgeGraph) -> set[str]:
    """Take back what pyrefly said of every file; returns these files."""
    said = set(graph.checked())
    for path in said:
        graph.set_checked(path, None)
    return said


def _python_files(graph: KnowledgeGraph) -> set[str]:
    return {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith(".py")}


def _importers(graph: KnowledgeGraph, files: Iterable[str]) -> set[str]:
    """The files that import one of ``files``, or a file that does, at any depth."""
    readers: dict[str, set[str]] = {}
    for edge in graph.get_edges(EdgeType.IMPORTS):
        readers.setdefault(edge.target_id.rsplit(":", 2)[0], set()).add(edge.source_id.rsplit(":", 2)[0])
    found, todo = set[str](), list(files)
    while todo:
        for reader in readers.get(todo.pop(), ()):
            if reader not in found:
                found.add(reader)
                todo.append(reader)
    return found


def search_path(files: Iterable[str]) -> list[str]:
    """The folders that Python finds the files' modules from: each that holds an outermost package, the deepest first, then the
    top of the repository, then those of files in no package. The first one that holds a file gives its module the name."""
    packages = {path.rpartition("/")[0] for path in files if path.endswith("/__init__.py")}
    holding: dict[str, None] = {}
    alone: dict[str, None] = {}
    for path in files:
        folder = path.rpartition("/")[0]
        found = alone
        while folder in packages and folder:
            folder, found = folder.rpartition("/")[0], holding
        found[folder] = None
    deepest_first = sorted(holding, key=lambda folder: (-len(folder.split("/")) if folder else 0, folder))
    return list(dict.fromkeys([*deepest_first, "", *alone]))


def _read(
    index: bytes,
    root: Path,
    modules: _Modules,
    calls: Mapping[tuple[str, Span], list[Declaration]],
) -> PythonAnswers:
    declared: dict[object, dict[str, Declaration]] = {}  # by file: two projects can each have a module ``tests.common``
    used: list[tuple[tuple[str, int, int], object, bool]] = []
    signatures: dict[str, list[bytes]] = {}
    for document in (value for number, value in _fields(index) if number == _DOCUMENTS and isinstance(value, bytes)):
        parts = list(_fields(document))
        path = dict(parts)[_PATH]
        if not isinstance(path, bytes):
            raise ValueError("a SCIP index with a document of no file")
        path = path.decode()
        # what other files can see of it: each global symbol with its type, and the text that holds bases and imports
        signatures[path] = [
            value for number, value in parts if number == _SYMBOLS and isinstance(value, bytes) and b"local " not in value[:9]
        ]
        signatures[path] += _HEADERS.findall(read_source(root / path))
        to_bytes = _Columns(root, path)
        for occurrence in (value for number, value in parts if number == _OCCURRENCES and isinstance(value, bytes)):
            entry = dict(_fields(occurrence))
            span, name, roles = entry.get(_RANGE), entry.get(_SYMBOL), entry.get(_ROLES, 0)
            if not isinstance(span, bytes) or not isinstance(name, bytes) or not isinstance(roles, int):
                continue
            line, column, *_ = _numbers(span)
            text = name.decode()
            if text.endswith(":"):
                continue  # the module itself, which stands on the first name of the file
            symbol = (path, text) if text.startswith("local ") else text  # a local name is one of its file
            place = (path, line + 1, to_bytes(line, column))
            if roles & _DEFINITION:
                declared.setdefault(symbol, {}).setdefault(path, Declaration(*place, "" if text.startswith("local ") else _qualified(text)))
            used.append((place, symbol, _is_outside(text)))
    places = _places(declared, used, modules)
    leads: dict[str, list[str]] = {path: [] for path in signatures}
    for place in sorted(places):  # without the lines of other files: a line more above a definition changes no link to it
        leads[place[0]].append(repr([(d.file, d.qualified) if d.file != place[0] else d for d in places[place]]))
    for path, span in sorted(calls):
        if path in leads:
            leads[path].append(repr([(d.file, d.qualified, d.everywhere) for d in calls[path, span]]))
    digests = {path: (_digest(sorted(signatures[path])), _digest([each.encode() for each in leads[path]])) for path in signatures}
    return PythonAnswers(places, calls, digests)


def _digest(parts: Iterable[bytes]) -> str:
    return hashlib.sha256(b"\0".join(parts)).hexdigest()[:16]


class _Report:
    """The report of the calls: for each module what it defines, and the targets of each call expression by its function."""

    def __init__(self, folder: Path, root: Path) -> None:
        self.folder, self.root = folder, root
        modules = json.loads((folder / _INDEX_OF_CALLS).read_text())["modules"]
        self.names = {int(number): module["info_filename"] for number, module in modules.items()}
        self.files = {
            int(number): path for number, module in modules.items() if (path := _inside(module["source_path"].get("FileSystem"), root))
        }
        self._defined: dict[int, _Defined] = {}

    def defined(self, module: int) -> _Defined:
        if module not in self._defined:
            self._defined[module] = _Defined.of(json.loads((self.folder / "definitions" / self.names[module]).read_text()))
        return self._defined[module]

    def declaration(self, target: dict[str, Any], everywhere: bool) -> Declaration | None:
        """Of a function or an instantiated class; None: outside the repository."""
        module = target["module_id"]
        if module not in self.files:
            return None
        defined = self.defined(module)
        if "class_name" in target:
            place, name = defined.classes[target["class_id"]].place, defined.qualified(target["class_id"])
        else:
            place, name = defined.functions[target["function_id"]]
        line, column = _start(place) if place else (0, 1)  # one that Python makes has no place
        return Declaration(self.files[module], line, column - 1, name, everywhere)

    def calls(self, asked: set[str]) -> dict[tuple[str, Span], list[Declaration]]:
        out: dict[tuple[str, Span], list[Declaration]] = {}
        for module, path in self.files.items():
            if path not in asked:
                continue
            for expressions in json.loads((self.folder / "call_graphs" / self.names[module]).read_text())["call_graphs"].values():
                for place, said in expressions.items():
                    call = said.get("Call")
                    if call is None or "|" in place:  # an implicit call has a mark behind its place
                        continue
                    targets = [target["target"] for target in call.get("call_targets", ())]
                    named = [target.get("Function") or target.get("Overrides") for target in targets]
                    named += [target["receiver_class"] for target in call.get("init_targets", ()) if target.get("receiver_class")]
                    if not named or any(target is None for target in named):
                        continue  # not resolved, or in a way that is not read here: the name may still say it
                    several = "unresolved" in call or len({json.dumps(target, sort_keys=True) for target in named}) > 1
                    ours = [
                        (target["module_name"], self.files[target["module_id"]]) for target in named if target["module_id"] in self.files
                    ]
                    if None in (taken := {_is_taken(name, file, path) for name, file in ours}):
                        continue
                    said_of = [self.declaration(target, not several and False not in taken) for target in named]
                    out[path, _span(place)] = list(dict.fromkeys(d for d in said_of if d is not None))
        return out


class _Class(NamedTuple):
    name: str
    place: str
    parent: Any  # what it is written in: "TopLevel", {"Class": ...}, {"Function": ...}


@dataclass
class _Defined:
    """What one module of the report defines, without the types that it says of each part."""

    functions: dict[str, tuple[str, str]]  # its place and full name
    classes: dict[int, _Class]

    @classmethod
    def of(cls, report: dict[str, Any]) -> _Defined:
        classes = {
            int(number): _Class(said["name"], said.get("name_location", ""), said["parent"])
            for number, said in report["class_definitions"].items()
        }
        defined = cls({}, classes)
        for number, said in report["function_definitions"].items():
            defined.functions[number] = said.get("name_location", ""), defined._full_name(said["name"], said["parent"])
        return defined

    def qualified(self, number: int) -> str:
        """``Outer.Row``, as the index of the names says it. "" for a class in a function: many can have one name in a file, so only
        its place tells which it is."""
        return self._full_name(self.classes[number].name, self.classes[number].parent)

    def _full_name(self, name: str, parent: Any) -> str:
        if not isinstance(parent, dict):
            return name
        around = self.qualified(parent["Class"]["class_id"]) if "Class" in parent else ""
        return f"{around}.{name}" if around else ""


def _span(place: str) -> Span:
    """``22:5-22:14``. This report counts the columns in bytes, from 1; the index of the names counts characters."""
    start, end = place.split("-")
    (line, column), (end_line, end_column) = _start(start), _start(end)
    return line, column - 1, end_line, end_column - 1


def _start(place: str) -> tuple[int, int]:
    """``22:5`` of ``22:5-22:14``: both from 1."""
    line, _, column = place.partition("-")[0].partition(":")
    return int(line), int(column)


def _inside(path: str | None, root: Path) -> str | None:
    """The path from the root, for a file of the repository."""
    found = Path(path) if path is not None else None
    for top in (root, root.resolve()):
        if found is not None and found.is_relative_to(top):
            return found.relative_to(top).as_posix()
    return None


def _is_taken(module: str, file: str, source: str) -> bool | None:
    """Whether the code in ``source`` gets ``module`` from ``file``, where pyrefly found it. None: no, a module of Python's own library
    has the name, ``json`` or ``types``. False: it may. Pyrefly looks into the project first; Python does so beside a script and in the
    package itself, by how the program is started."""
    top = module.partition(".")[0]
    if top not in sys.stdlib_module_names or source == file:
        return True
    folder = file.removesuffix(".py").removesuffix("/__init__").removesuffix(module.replace(".", "/"))
    return False if source.rpartition("/")[0] == folder.rstrip("/") or source.startswith(f"{folder}{top}/") else None


class _Modules:
    """The file of a module, found as pyrefly finds it: in the first folder of the search path that has it."""

    def __init__(self, roots: Iterable[str], files: set[str]) -> None:
        self.roots, self.files = [f"{root}/" if root else "" for root in roots], files

    def file(self, module: str) -> str | None:
        path = module.replace(".", "/")
        places = (f"{root}{path}{end}" for root in self.roots for end in ("/__init__.py", ".py"))
        return next((place for place in places if place in self.files), None)


def _places(
    declared: Mapping[object, Mapping[str, Declaration]], used: Iterable[tuple[tuple[str, int, int], object, bool]], modules: _Modules
) -> dict[tuple[str, int, int], list[Declaration]]:
    by_name = {(d.file, d.qualified): d for symbol, files in declared.items() if isinstance(symbol, str) for d in files.values()}
    found: dict[tuple[str, int, int], list[Declaration]] = {}
    for place, symbol, outside in used:
        if outside:
            found.setdefault(place, [])
            continue
        files = declared.get(symbol, {})
        declaration = files.get(place[0])  # a module's own names are its own
        if declaration is None and files:
            by_import = modules.file(_module(symbol)) if isinstance(symbol, str) else None
            declaration = files.get(by_import or "") or min(files.values())
        if declaration is None and isinstance(symbol, str):  # in a file that was not asked, or by another name of its module
            rest, file = symbol.split(" ", 4)[-1].partition("/")[2], modules.file(_module(symbol))
            if file is not None:
                declaration = by_name.get((file, _qualified(rest)), Declaration(file, 0, 0, _qualified(rest)))
        if declaration is not None and isinstance(symbol, str):
            taken = _is_taken(_module(symbol), declaration.file, place[0])
            if taken is None:
                continue  # it says nothing of the place: our own rules go on
            declaration = declaration._replace(everywhere=declaration.everywhere and taken)
        if declaration is not None and declaration not in found.setdefault(place, []):
            found[place].append(declaration)
    return found


def _module(symbol: str) -> str:
    return symbol.split(" ", 4)[-1].partition("/")[0].strip("`")


def _is_outside(symbol: str) -> bool:
    """``scip-python python PACKAGE VERSION ...``: a package other than the project itself."""
    parts = symbol.split(" ", 4)
    return len(parts) == 5 and parts[2] != _PROJECT


def _qualified(symbol: str) -> str:
    """``Cart.total`` of ``scip-python python . . `shop.cart`/Cart#total().``."""
    names = symbol.rpartition("/")[2].split("#")
    return ".".join(name.removesuffix(".").removesuffix("()") for name in names if name)


class _Columns:
    """Characters of a line (as the index counts) -> bytes (as the syntax tree does); the file is read only for lines that differ."""

    def __init__(self, root: Path, path: str) -> None:
        source = read_source(root / path) or b""
        self.lines = None if source.isascii() else source.decode("utf-8", errors="replace").split("\n")

    def __call__(self, line: int, column: int) -> int:
        if self.lines is None or line >= len(self.lines):
            return column
        return len(self.lines[line][:column].encode("utf-8", errors="replace"))


def _fields(message: bytes) -> Iterator[tuple[int, int | bytes]]:
    """The fields of a protocol buffer message: number and value, of the two kinds that SCIP uses."""
    at = 0
    while at < len(message):
        key, at = _number(message, at)
        if key & 7 == 0:
            value, at = _number(message, at)
            yield key >> 3, value
        elif key & 7 == 2:
            size, at = _number(message, at)
            if size > len(message) - at:
                raise ValueError("a SCIP index that ends in the middle")
            yield key >> 3, message[at : at + size]
            at += size
        else:
            raise ValueError(f"not a SCIP index: wire type {key & 7}")


def _number(message: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = message[at]
        value |= (byte & 127) << shift
        at, shift = at + 1, shift + 7
        if byte < 128:
            return value, at


def _numbers(packed: bytes) -> list[int]:
    out, at = [], 0
    while at < len(packed):
        value, at = _number(packed, at)
        out.append(value)
    return out
