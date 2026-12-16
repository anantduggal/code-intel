"""Link the names in a natural-language query to the definitions they name.

An issue, a stack trace or a question names code: `QuerySet.delete()`, ``django.db.models.deletion.Collector``,
``ModelAdmin``, ``get_queryset``, ``django/forms/models.py``. BM25 over a long text treats those names as a few
words among hundreds, so the definition they name can rank far down. Exact-name pinning catches a name only when it
is the whole query. Here each name in the text is looked up on its own.

What counts as a name (generic English words never do):
- a backticked span;
- a dotted path (``a.b.C.d``). It names a module file when the whole path is one (``a/b/C/d.py``); otherwise it
  yields ``C.d``, then ``d``, then the longest prefix that is a file of the repo. A sentence-initial capital
  (``Django.db.models.deletion``) still finds ``django/db/models/deletion.py``;
- CamelCase with two humps or more (``ModelAdmin``, not ``Django``);
- snake_case (``get_queryset``);
- a call (``delete(``) when the name has at least 4 characters;
- a ``.py`` path.

A name is linked only when it is specific, and only to definitions spelled exactly that way: exact-name pinning
matches case-insensitively, which in prose let the module name ``deletion`` link to a ``DELETION`` constant. It must
name between 1 and ``MAX_DEFINITIONS`` non-test definitions:
``Model`` or ``save`` name hundreds, and pinning them would bury the answer. Measured on SWE-bench Lite
Django localization (LocAgent Acc@k, n=20): hard pins of every name took file@1 0.20 -> 0.45 but pinned generic names. The
specificity filter keeps the gain and drops those.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property

from search.symbols import SymbolIndex

#: A name that names more non-test definitions than this is too generic to pin.
MAX_DEFINITIONS = 3
#: At most this many linked definitions are pinned. An issue that names 20 things names some in passing.
MAX_LINKED = 10

_BACKTICK = re.compile(r"`([^`\n]{2,120})`")
_DOTTED = re.compile(r"(?<![\w./-])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?!\.?[\w/])")
_CAMEL = re.compile(r"(?<![\w./-])[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+(?!\.?\w)")
_SNAKE = re.compile(r"(?<![\w./-])_{0,2}[a-z][a-z0-9]*(?:_[a-z0-9]+)+_{0,2}(?!\.?\w)")
_CALL = re.compile(r"(?<![\w.])([A-Za-z_]\w{3,})\(")
_PATH = re.compile(r"(?<![\w/.-])((?:[\w-]+/)+[\w-]+\.py)\b")
_IDENT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z")
_NOT_NAMES = frozenset({"None", "True", "False", "self", "cls", "this", "null", "undefined", "print", "len"})


def is_natural_language(query: str) -> bool:
    """A query of several words, as opposed to one name (which exact-name pinning already answers)."""
    return len(query.split()) >= 3


def mentioned_names(text: str) -> list[str]:
    """Identifier-shaped names in ``text``, in order of first mention, each once."""
    found: list[tuple[int, str]] = []
    for m in _BACKTICK.finditer(text):
        inner = m.group(1).strip().rstrip("()").strip()
        call = re.match(r"([A-Za-z_][\w.]*)\(", inner)
        if call:
            inner = call.group(1)
        if _IDENT.match(inner):
            found.append((m.start(), inner))
    for rx in (_DOTTED, _CAMEL, _SNAKE):
        found.extend((m.start(), m.group(0)) for m in rx.finditer(text))
    found.extend((m.start(), m.group(1)) for m in _CALL.finditer(text))
    out: list[str] = []
    for _, name in sorted(found):
        if name not in out and name not in _NOT_NAMES and not name.endswith(".py"):
            out.append(name)
    return out


#: A CPython traceback frame (``File "/x/django/db/models/query.py", line 12, in filter``) with the source line that
#: follows it, or a pytest one (``django/db/models/query.py:12: in filter``).
_FRAME = re.compile(r'File "([^"\n]+)", line (\d+), in ([\w<>]+)[^\n]*(?:\n[ \t]+[^\n]*)?')
_PYTEST_FRAME = re.compile(r"^([\w./\\-]+\.py):(\d+): in (\w+)[^\n]*$", re.MULTILINE)


def traceback_frames(text: str) -> list[tuple[str, int, str]]:
    """(path, line, function) of every traceback frame in ``text``, innermost first (the reverse of print order)."""
    frames = [(m.start(), m.group(1), int(m.group(2)), m.group(3)) for m in _FRAME.finditer(text)]
    frames += [(m.start(), m.group(1), int(m.group(2)), m.group(3)) for m in _PYTEST_FRAME.finditer(text)]
    return [(path, line, name) for _, path, line, name in sorted(frames, reverse=True)]


def without_frames(text: str) -> str:
    """``text`` with traceback frames and their source lines removed: they are linked exactly, not by name."""
    return _PYTEST_FRAME.sub("", _FRAME.sub("", text))


def mentioned_paths(text: str) -> list[str]:
    return list(dict.fromkeys(m.group(1) for m in _PATH.finditer(text)))


@dataclass
class EntityLinker:
    symbols: SymbolIndex
    max_definitions: int = MAX_DEFINITIONS
    max_linked: int = MAX_LINKED

    def __post_init__(self) -> None:
        self._files = {e.file_path: e.id for e in self.symbols.entries.values() if e.kind == "File"}

    @cached_property
    def _definitions_by_file(self) -> dict[str, list[str]]:
        """Non-test definitions per file in source order; built on first use, since plain linking never needs it."""
        by_file: dict[str, list[tuple[int, str]]] = {}
        for e in self.symbols.entries.values():
            if e.kind != "File" and not e.is_test:
                by_file.setdefault(e.file_path, []).append((e.start_line or 0, e.id))
        return {path: [i for _, i in sorted(rows)] for path, rows in by_file.items()}

    def members(self, node_id: str) -> list[str]:
        """The non-test definitions inside a class (its methods) or a file, in source order; [] for anything else."""
        e = self.symbols.get(node_id)
        if e is None or e.kind not in ("Class", "File"):
            return []
        inside = self._definitions_by_file.get(e.file_path, [])
        prefix = f"{e.file_path}:{e.key}."
        return list(inside) if e.kind == "File" else [i for i in inside if i.startswith(prefix)]

    def _definitions(self, name: str) -> list[str]:
        """The non-test definitions spelled exactly ``name``, or none when more than ``max_definitions`` share it."""
        ids = [
            i
            for i in self.symbols.exact(name)
            if not (e := self.symbols.entries[i]).is_test and e.kind != "File" and name in (e.name, e.key)
        ]
        return ids if 0 < len(ids) <= self.max_definitions else []

    def _repo_file(self, path: str) -> str | None:
        """The repo path an absolute or site-packages path ends with (``/venv/.../django/x.py`` -> ``django/x.py``)."""
        parts = path.replace("\\", "/").split("/")
        for i in range(len(parts)):
            candidate = "/".join(parts[i:])
            if candidate in self._files:
                return candidate
        return None

    def _frame(self, path: str, line: int, name: str) -> list[str]:
        """The definitions a traceback frame names: ``name`` inside the frame's file, the one spanning ``line`` first."""
        file_path = self._repo_file(path)
        if file_path is None or name.startswith("<"):
            return []
        entries = self.symbols.entries
        ids = [d for d in self.members(self._files[file_path]) if entries[d].key.rsplit(".", 1)[-1] == name]
        spanning = [d for d in ids if (entries[d].start_line or 0) <= line <= (entries[d].end_line or 0)]
        return (spanning or ids)[: self.max_definitions]

    def _file(self, path: str) -> str | None:
        """The File id for a repo path, also when only its first letter was capitalised (start of a sentence)."""
        return self._files.get(path) or self._files.get(path[:1].lower() + path[1:])

    def _candidates(self, name: str) -> list[tuple[str, str]]:
        """(kind, value) lookups for one mentioned name: the most specific first."""
        if "." not in name:
            return [("name", name)]
        parts = name.split(".")
        out = [("file", "/".join(parts) + ".py"), ("file", "/".join(parts) + "/__init__.py")]
        out += [("name", ".".join(parts[-2:])), ("name", parts[-1])]
        for n in range(len(parts) - 1, 0, -1):  # longest module prefix that is a file: a.b.c.D -> a/b/c.py
            out.append(("file", "/".join(parts[:n]) + ".py"))
        return out

    def link(self, text: str, allowed: set[str] | None = None, traceback: bool = True) -> list[str]:
        """Definitions (and files) that ``text`` names, in order of first mention, at most ``max_linked``.

        With ``traceback``, the frames of a pasted traceback are linked first, innermost first, each to the function
        of that name in the frame's file. By name alone, the outer frames (``execute_from_command_line``...) used up
        ``max_linked`` before the frame that failed, and a frame's ``handle`` or ``run_from_argv`` linked a namesake
        in another file, or nothing.
        """
        linked = _Linked(self.max_linked, allowed)
        if traceback:
            for frame in traceback_frames(text):
                linked.add(self._frame(*frame))
            text = without_frames(text)
        for path in mentioned_paths(text):
            linked.add([self._files[p] for p in (path, path.lstrip("./")) if p in self._files][:1])
        for name in mentioned_names(text):
            if linked.full:
                break
            linked.add(self._named(name))
        return linked.ids

    def _named(self, name: str) -> list[str]:
        """What one mentioned name links to: the first of its candidate lookups (``_candidates``) that finds anything."""
        for kind, value in self._candidates(name):
            ids = self._lookup(kind, value)
            if ids:
                return ids
        return []

    def _lookup(self, kind: str, value: str) -> list[str]:
        if kind == "file":
            file_id = self._file(value)
            return [file_id] if file_id is not None else []
        return self._definitions(value)


class _Linked:
    """Linked ids in the order they were linked: each once, only allowed ones, and at most ``cap``."""

    def __init__(self, cap: int, allowed: set[str] | None) -> None:
        self.ids: list[str] = []
        self._cap = cap
        self._allowed = allowed

    @property
    def full(self) -> bool:
        return len(self.ids) >= self._cap

    def add(self, ids: Iterable[str]) -> None:
        for i in ids:
            if self.full:
                return
            if i not in self.ids and (self._allowed is None or i in self._allowed):
                self.ids.append(i)
