"""Extractive documentation pages for an indexed repository, built from its code graph.

``generate_docs(graph, repo_root, out_dir)`` writes one Markdown page per module (a folder of source files), an
``index.md`` that maps the whole repository, and a ``docs.json`` sidecar that lists every fact the pages state
(a symbol at ``path:line``, a call edge, a count), so the pages can be checked against the source and an independent
resolver (``eval/docs_facts.py``).

No LLM and no network. Every sentence is either copied from the code (docstrings) or computed from the graph. The
output is deterministic for a given graph and commit: there are no timestamps, and git recency is measured from the
HEAD commit's date, so a CI job that regenerates the pages commits only when the code changed.
"""

from __future__ import annotations

import ast
import itertools
import json
import logging
import math
import os
import posixpath
import re
import subprocess
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from code_intel.agent.setup import _write
from code_intel.constants import DEFINITION_KINDS, MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.of_file import as_written, is_python_text
from search.text_repr import resolve_source_path

MANIFEST_NAME = "docs.json"
MANIFEST_VERSION = 1

CALLABLE_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK})
TYPE_KINDS = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM, NodeKind.TYPE_ALIAS})
SOURCE_EXTENSIONS = frozenset({".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".go"})
ROOT_PAGE = "_root"
FRONTEND_MOUNT = "frontend/"  # where `--frontend` mounts a second repository in the graph and on the pages


logger = logging.getLogger(__name__)


# ── options and results ──────────────────────────────────────────────────────────────────────────


HISTORY_ROWS = 5  # latest non-mechanical changes listed per module page
#: Files whose docstring is the package's own, in the order they are looked for.
_PACKAGE_DOC_FILES = ("__init__.py", "doc.go", "index.ts", "index.js")
# Examples and tool folders often explain themselves in a README and carry no docstring, so a folder's README is the
# last place its purpose is read from. Its first prose paragraph is quoted as written, so the grader finds it there.
_README_FILES = ("README.md", "README.rst", "README.txt", "README")
# The start of a line that opens no prose: a heading or its underline, a shell line, a badge or an image, a directive,
# a code fence, HTML, a table row or a list item.
_NOT_PROSE = re.compile(r"(#|=+$|-+$|~+$|\$ |\[!\[|!\[|\.\. |```|~~~|<|\||[-*+] |\d+\. )")


@dataclass(frozen=True)
class DocsOptions:
    """What to generate. The defaults suit a CI job: every non-test module, with git history."""

    include_tests: bool = False
    git: bool = True
    only: tuple[str, ...] = ()  # folder prefixes; empty = every module
    top: int = 10  # rows per ranked table
    call_map_size: int = 12  # symbols drawn in a module's call map
    max_commits: int = 5000  # commits read per repository, counting only those that change documented code
    frontend_root: Path | None = None  # source root of paths under frontend/
    dry_run: bool = False  # compute every page and report what would change; write nothing


@dataclass
class PageInfo:
    module: str
    page: str  # path relative to the output folder
    files: int
    symbols: int
    facts: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class PageFacts:
    """What a summarizer may ground on: the page's checked facts and its extractive text (no summary in it)."""

    module: str
    page: str
    facts: list[dict[str, Any]]
    text: str


#: A summarizer turns one page's facts into a short paragraph (an LLM call, say). It may raise; the page still gets
#: written, keeping whatever summary it had.
Summarizer = Callable[[PageFacts], str]

SUMMARY_START = "<!-- summary:start -->"
SUMMARY_END = "<!-- summary:end -->"
SUMMARY_NOTE = "_Written by a language model from the facts on this page. The facts are checked; this paragraph is not._"
SUMMARY_STALE = "_Possibly stale: the module changed after this summary was written._"


def _summary_block(text: str, stale: bool) -> str:
    lines = [SUMMARY_START, SUMMARY_NOTE, ""]
    if stale:
        lines += [SUMMARY_STALE, ""]
    return "\n".join([*lines, text.strip(), SUMMARY_END, ""]) + "\n"


def _old_summary(page_text: str) -> tuple[str, bool] | None:
    """(summary text, marked stale) from a page written earlier, or None if it has no summary block."""
    if SUMMARY_START not in page_text or SUMMARY_END not in page_text:
        return None
    body = page_text.split(SUMMARY_START, 1)[1].split(SUMMARY_END, 1)[0]
    stale = SUMMARY_STALE in body
    body = body.replace(SUMMARY_NOTE, "").replace(SUMMARY_STALE, "").strip()
    return (body, stale) if body else None


def _with_summary(text: str, block: str) -> str:
    """*text* with *block* right under its title (the first line)."""
    title, _, rest = text.partition("\n\n")
    return f"{title}\n\n{block}{rest}"


def _summarize(
    info: PageInfo, text: str, old_text: str | None, old_facts: list[dict[str, Any]] | None, summarizer: Summarizer | None
) -> str:
    """The page text with its summary, under the rule agreed for CI (decisions/0008):
    - facts unchanged and a summary exists: keep it byte for byte (LLM output is not deterministic, so asking again
      would churn every docs PR);
    - facts changed (or no summary yet) and a summarizer: ask it; if it fails, fall through to the next rule;
    - no summarizer (a keyless CI run): keep the old summary, marked stale when the facts changed; never delete it,
      or a keyless run would wipe every keyed summary.
    """
    old = _old_summary(old_text) if old_text else None
    changed = old_facts != info.facts
    if old and not changed:
        return _with_summary(text, _summary_block(old[0], old[1]))
    if summarizer is not None:
        try:
            fresh = summarizer(PageFacts(info.module, info.page, info.facts, text)).strip()
        except Exception as exc:  # noqa: BLE001 -- a failed LLM call must never block a page
            logger.warning("summary for %s failed (%s); keeping the previous one", info.page, exc)
            fresh = ""
        if fresh:
            return _with_summary(text, _summary_block(fresh, stale=False))
    if old:
        return _with_summary(text, _summary_block(old[0], stale=True))
    return text


@dataclass
class DocsResult:
    out_dir: Path
    pages: list[PageInfo]
    manifest_path: Path
    removed: list[str]
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def stale(self) -> bool:
        """True when the pages on disk differ from what the graph says (something was, or would be, written)."""
        return bool(self.added or self.changed or self.removed)

    def to_json(self) -> dict[str, Any]:
        return {
            "out_dir": str(self.out_dir),
            "manifest": str(self.manifest_path),
            "dry_run": self.dry_run,
            "pages": [{"module": p.module, "page": p.page, "files": p.files, "symbols": p.symbols, "facts": len(p.facts)} for p in self.pages],
            "added": self.added,
            "changed": self.changed,
            "removed": self.removed,
            "unchanged": len(self.pages) - len(self.added) - len(self.changed),
        }


# ── path helpers ─────────────────────────────────────────────────────────────────────────────────


def is_source_path(path: str) -> bool:
    return posixpath.splitext(path)[1] in SOURCE_EXTENSIONS


def is_test_path(path: str) -> bool:
    """A test file or a file inside a test folder (``tests/``, ``__tests__/``, ``test_*.py``, ``*_test.go``, ``*.spec.ts``).

    Stricter than the parser's ``_is_test_file``: a package named ``test`` (a library's test *utilities*, such as a
    web framework's test client) is documented as source.
    """
    parts = path.split("/")
    name = parts[-1]
    if name.startswith("test_") or name.endswith(("_test.py", "_test.go")) or name in ("conftest.py",):
        return True
    if re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name):
        return True
    return any(p in ("tests", "__tests__", "testing") for p in parts[:-1])


def module_of_path(file_path: str) -> str:
    return posixpath.dirname(file_path)


def page_path(module: str) -> str:
    return f"modules/{module or ROOT_PAGE}.md"


def _rel_link(from_page: str, to_page: str) -> str:
    return posixpath.relpath(to_page, posixpath.dirname(from_page) or ".")


def _one_line(text: str | None, limit: int = 140) -> str:
    """First paragraph of a docstring, on one line, cut at *limit* characters."""
    if not text:
        return ""
    text = re.sub(r'^[rRuUbBfF]{0,2}("""|\'\'\'|"|\')', "", text.strip())
    text = re.sub(r'("""|\'\'\')$', "", text.strip())
    para = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    line = " ".join(para.split())
    if len(line) > limit:
        cut = line[: limit - 1].rsplit(" ", 1)[0]
        line = cut.rstrip(",;:") + "…"
    return line


def _md(text: str) -> str:
    """Escape a value for a Markdown table cell."""
    return text.replace("|", "\\|").replace("\n", " ")


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def _mermaid_label(text: str) -> str:
    return text.replace('"', "#quot;").replace("<", "#lt;").replace(">", "#gt;")


# ── source reading (docstrings) ──────────────────────────────────────────────────────────────────


class _Sources:
    """Reads module docstrings from the checkout; caches per file."""

    def __init__(self, repo_root: Path, frontend_root: Path | None) -> None:
        self.repo_root = repo_root
        self.frontend_root = frontend_root
        self._doc: dict[str, str] = {}

    def _abs(self, rel: str) -> Path | None:
        if rel.startswith(FRONTEND_MOUNT) and self.frontend_root is None:
            return None
        return resolve_source_path(rel, {"": self.repo_root} | ({FRONTEND_MOUNT: self.frontend_root} if self.frontend_root else {}))

    def text(self, rel: str) -> str:
        path = self._abs(rel)
        if path is None or not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def module_doc(self, rel: str) -> str:
        if rel in self._doc:
            return self._doc[rel]
        doc = ""
        path = self._abs(rel)
        if path is not None and path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if rel.endswith(".pyi") or is_python_text(rel, text):
                try:
                    doc = ast.get_docstring(ast.parse(text)) or ""
                except (SyntaxError, ValueError):
                    doc = ""
            elif rel.endswith(".go"):
                doc = _go_package_comment(text)
            else:
                doc = _leading_block_comment(text)
        self._doc[rel] = doc
        return doc


def _go_package_comment(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("//"):
            lines.append(s[2:].strip())
        elif s.startswith("package "):
            return "\n".join(lines) if lines and lines[0].startswith("Package ") else ""
        else:
            lines = []
    return ""


def _leading_block_comment(text: str) -> str:
    m = re.match(r"\s*/\*\*(.*?)\*/", text, re.DOTALL)
    if not m:
        return ""
    body = [re.sub(r"^\s*\*\s?", "", ln) for ln in m.group(1).splitlines()]
    doc = "\n".join(body).strip()
    return "" if doc.startswith("@") else doc


# ── git history ──────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Commit:
    sha: str
    author: str
    date: str  # ISO 8601
    subject: str
    files: tuple[str, ...]
    body: str = ""  # the message after the subject: where a commit states why it was made


@dataclass
class History:
    """The commits the pages read, and what is known about them as a whole."""

    commits: list[Commit] = field(default_factory=list)
    complete: bool = False  # read back to the first commit: the oldest one touching a module is the one that added it
    prs: dict[str, int] = field(default_factory=dict)  # sha -> PR number from its first-parent merge (`why`'s rule)


def _is_shallow(repo_root: Path) -> bool:
    try:
        out = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=repo_root, capture_output=True,
                             text=True, check=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip() == "true"


def read_git_history(repo_root: Path, max_commits: int, prefix: str = "", paths: Sequence[str] = ()) -> list[Commit]:
    """Newest-first commits with their message bodies and the files each touched (merges skipped). With ``paths``
    (git pathspecs), only the commits that change one of them, so ``max_commits`` counts those alone. Empty when git
    is unavailable."""
    fmt = "%x1e%H%x1f%an%x1f%cI%x1f%s%x1f%b%x1f"  # the body ends with a separator: the file list follows it
    cmd = ["git", "log", "--no-merges", f"--max-count={max_commits}", f"--format={fmt}", "--name-only", "--no-renames"]
    if paths:
        # --full-history: a path-limited log otherwise prunes side-branch commits the unlimited one lists
        cmd += ["--full-history", "--", *paths]
    try:
        out = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    commits: list[Commit] = []
    for block in out.split("\x1e"):
        block = block.strip("\n")
        if not block:
            continue
        parts = block.split("\x1f")
        if len(parts) != 6:
            continue
        sha, author, date, subject, body, rest = parts
        files = tuple(prefix + f for f in rest.splitlines() if f.strip())
        commits.append(Commit(sha.strip(), author, date, subject, files, body.strip()))
    return commits


def _pathspecs(files: Iterable[str]) -> list[str]:
    """Git pathspecs for ``files``: one per folder and extension (``:(glob)shop/*.py``), so the command line stays
    short on a large repository. In a glob pathspec ``*`` does not cross ``/``, so sub-folders, which are pages of
    their own, stay out. A file with no extension, or a glob character in its path, is named literally."""
    specs: set[str] = set()
    for path in files:
        folder, name = posixpath.split(path)
        ext = posixpath.splitext(name)[1]
        literal = not ext or any(ch in path for ch in "*?[\\")
        specs.add(f":(literal){path}" if literal else f":(glob){folder + '/' if folder else ''}*{ext}")
    return sorted(specs)


def _age_days(iso: str, ref: datetime) -> float:
    try:
        return max(0.0, (ref - datetime.fromisoformat(iso)).total_seconds() / 86400)
    except ValueError:
        return 0.0


# ── graph index ──────────────────────────────────────────────────────────────────────────────────


@dataclass
class Module:
    path: str
    files: list[Node]
    symbols: list[Node]
    is_test: bool

    @property
    def title(self) -> str:
        return self.path or "(repository root)"


class _Index:
    """Everything the pages need, computed once in O(nodes + edges)."""

    def __init__(self, graph: KnowledgeGraph, sources: _Sources | None = None) -> None:
        self.graph = graph
        self.calls_in: dict[str, list[Edge]] = defaultdict(list)
        self.calls_out: dict[str, list[Edge]] = defaultdict(list)
        self.children: dict[str, list[str]] = defaultdict(list)  # class -> methods (DEFINES)
        self.parent: dict[str, str] = {}
        self.extends_in: dict[str, list[str]] = defaultdict(list)
        self.extends_out: dict[str, list[str]] = defaultdict(list)
        self.uses_type_in: dict[str, set[str]] = defaultdict(set)
        self.imports_out: dict[str, list[Edge]] = defaultdict(list)
        self.routes: list[tuple[Node, Node, bool]] = []  # route, handler, whether it only may be the handler
        self.coupled: list[Edge] = []
        self.members: dict[str, list[str]] = defaultdict(list)  # community -> symbols
        for e in graph.iter_edges():
            t = e.type
            if t == EdgeType.CALLS:
                self.calls_in[e.target_id].append(e)
                self.calls_out[e.source_id].append(e)
            elif t == EdgeType.DEFINES:
                src = graph.get_node(e.source_id)
                if src is not None and src.kind in TYPE_KINDS:
                    self.children[e.source_id].append(e.target_id)
                    self.parent[e.target_id] = e.source_id
            elif t == EdgeType.EXTENDS or t == EdgeType.IMPLEMENTS:
                self.extends_in[e.target_id].append(e.source_id)
                self.extends_out[e.source_id].append(e.target_id)
            elif t == EdgeType.USES_TYPE:
                self.uses_type_in[e.target_id].add(e.source_id)
            elif t == EdgeType.IMPORTS:
                self.imports_out[e.source_id].append(e)
            elif t == EdgeType.ROUTES_TO:
                ep, handler = graph.get_node(e.source_id), graph.get_node(e.target_id)
                if ep is not None and handler is not None:
                    self.routes.append((ep, handler, e.confidence <= MAY_RUN))
            elif t == EdgeType.COUPLED_WITH:
                self.coupled.append(e)
            elif t == EdgeType.MEMBER_OF:
                self.members[e.target_id].append(e.source_id)

        files_by_module: dict[str, list[Node]] = defaultdict(list)
        self.source_files: dict[str, Node] = {}
        for n in graph.iter_nodes():
            if n.kind == NodeKind.FILE and is_source_path(as_written(n)):
                self.source_files[n.file_path] = n
                files_by_module[module_of_path(n.file_path)].append(n)
        symbols_by_module: dict[str, list[Node]] = defaultdict(list)
        self.symbols: dict[str, Node] = {}
        for n in graph.iter_nodes():
            if n.kind in DEFINITION_KINDS and n.file_path in self.source_files:
                self.symbols[n.id] = n
                symbols_by_module[module_of_path(n.file_path)].append(n)
        self.modules: dict[str, Module] = {}
        for path in sorted(files_by_module):
            files = sorted(files_by_module[path], key=lambda f: f.file_path)
            syms = sorted(symbols_by_module.get(path, []), key=lambda s: (s.file_path, s.start_line or 0, s.id))
            test = all(is_test_path(f.file_path) for f in files)
            self.modules[path] = Module(path, files, syms, test)

        self.test_nodes = {nid for nid, n in self.symbols.items() if is_test_path(n.file_path)}
        self.test_nodes |= {f.id for f in self.source_files.values() if is_test_path(f.file_path)}
        self.named_in_tests = self._named_in_tests(sources) if sources is not None else set()
        self.reached_by_tests = self._reach(self.test_nodes | self.named_in_tests) | self.named_in_tests

    def module_of(self, node_id: str) -> str | None:
        n = self.symbols.get(node_id) or self.graph.get_node(node_id)
        if n is None or n.file_path not in self.source_files:
            return None
        return module_of_path(n.file_path)

    def _named_in_tests(self, sources: _Sources) -> set[str]:
        """Top-level functions and classes whose name is unique in the repo and appears in a test file.

        Tests often call the public API through the package (``pkg.func(...)``), a call the static graph may not
        bind to the definition. A unique name is unambiguous, so a mention is a reliable sign the test uses it.
        """
        by_name: dict[str, list[str]] = defaultdict(list)
        for nid, n in self.symbols.items():
            if n.kind != NodeKind.METHOD and n.kind != NodeKind.CONSTANT and not is_test_path(n.file_path):
                by_name[n.name].append(nid)
        unique = {name: ids[0] for name, ids in by_name.items() if len(ids) == 1 and len(name) >= 4}
        words: set[str] = set()
        for rel in self.source_files:
            if is_test_path(rel):
                words |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", sources.text(rel)))
        return {nid for name, nid in unique.items() if name in words}

    def _reach(self, seeds: set[str]) -> set[str]:
        """Symbols the seeds reach: resolved calls, plus the methods of every class reached and of its bases.

        A test that builds an object goes on to call its methods through the object, and the static graph often
        cannot resolve those receiver calls; counting the methods of a reached class keeps "untested" from
        listing code the tests plainly run. ``eval/docs_facts.py --coverage`` measures the estimate against
        coverage.py.
        """
        seen = set(seeds)
        queue = deque(seeds)

        def visit(nid: str) -> None:
            if nid not in seen:
                seen.add(nid)
                queue.append(nid)

        while queue:
            nid = queue.popleft()
            for e in self.calls_out.get(nid, ()):
                visit(e.target_id)
            node = self.symbols.get(nid)
            if node is not None and node.kind == NodeKind.METHOD and nid in self.parent:
                for override in self._overrides(self.parent[nid], node.name):  # virtual dispatch
                    visit(override)
            if node is not None and node.kind in TYPE_KINDS:
                stack, done = [nid], set()
                while stack:
                    cls = stack.pop()
                    if cls in done:
                        continue
                    done.add(cls)
                    for child in self.children.get(cls, ()):
                        visit(child)
                    stack.extend(self.extends_out.get(cls, ()))
        return seen - seeds

    def _overrides(self, cls: str, name: str) -> list[str]:
        found: list[str] = []
        stack, done = list(self.extends_in.get(cls, ())), set()
        while stack:
            sub = stack.pop()
            if sub in done:
                continue
            done.add(sub)
            for child in self.children.get(sub, ()):
                node = self.symbols.get(child)
                if node is not None and node.name == name:
                    found.append(child)
            stack.extend(self.extends_in.get(sub, ()))
        return found

    def distinct_callers(self, nid: str) -> set[str]:
        return {e.source_id for e in self.calls_in.get(nid, ())}

    def class_referrers(self, cid: str) -> set[str]:
        """Nodes outside the class that call it or its methods, subclass it or use it as a type."""
        inside = {cid, *self.children.get(cid, ())}
        refs: set[str] = set()
        for nid in inside:
            refs |= {e.source_id for e in self.calls_in.get(nid, ())}
        refs |= set(self.extends_in.get(cid, ()))
        refs |= self.uses_type_in.get(cid, set())
        return refs - inside


def calls_traced(n: Node) -> bool:
    """False for symbols of a language plug-in below L3 (``calls_traced: False``): absent CALLS edges mean nothing."""
    return not (n.metadata and n.metadata.get("calls_traced") is False)


def _loc(n: Node) -> str:
    return f"{n.file_path}:{n.start_line}" if n.start_line else n.file_path


def _display(n: Node, idx: _Index) -> str:
    """``Class.method`` for methods, the bare name otherwise."""
    parent = idx.parent.get(n.id)
    if n.kind == NodeKind.METHOD and parent:
        p = idx.graph.get_node(parent)
        if p is not None:
            return f"{p.name}.{n.name}"
    return n.name


def _sym_fact(n: Node, idx: _Index, section: str) -> dict[str, Any]:
    return {"t": "sym", "id": n.id, "name": n.name, "kind": str(n.kind), "path": n.file_path, "line": n.start_line, "section": section}


# ── page builder ─────────────────────────────────────────────────────────────────────────────────


class _PageWriter:
    def __init__(self, page: str) -> None:
        self.page = page
        self.lines: list[str] = []
        self.facts: list[dict[str, Any]] = []

    def add(self, *lines: str) -> None:
        self.lines.extend(lines)

    def link(self, module: str, label: str | None = None) -> str:
        return f"[{_md(label or (module or '(root)'))}]({_rel_link(self.page, page_path(module))})"

    def text(self) -> str:
        out: list[str] = []
        for line in self.lines:
            if line == "" and out and out[-1] == "":
                continue
            out.append(line)
        return "\n".join(out).rstrip() + "\n"


def _module_purpose(mod: Module, sources: _Sources, idx: _Index | None = None) -> tuple[str, str]:
    """(purpose, where it came from): the package docstring, else the docstring of the module's most-used file."""
    by_name = {posixpath.basename(f.file_path): f for f in mod.files}
    for cand in _PACKAGE_DOC_FILES:
        f = by_name.get(cand)
        if f is not None:
            doc = sources.module_doc(f.file_path)
            if doc:
                return doc, f.file_path
    go = [f for f in mod.files if f.file_path.endswith(".go")]
    for f in go:
        doc = sources.module_doc(f.file_path)
        if doc:
            return doc, f.file_path
    if len(mod.files) == 1:
        doc = sources.module_doc(mod.files[0].file_path)
        if doc:
            return doc, mod.files[0].file_path
    if idx is not None:
        used: Counter[str] = Counter()
        for s in mod.symbols:
            used[s.file_path] += len(idx.distinct_callers(s.id))
        for f in sorted(mod.files, key=lambda f: (-used.get(f.file_path, 0), f.file_path)):
            if used.get(f.file_path, 0) == 0:
                break
            doc = sources.module_doc(f.file_path)
            if doc:
                return doc, f.file_path
    return _readme_purpose(mod, sources)


def _readme_purpose(mod: Module, sources: _Sources) -> tuple[str, str]:
    """(the first prose paragraph of the folder's README, its path), or ("", "") when it has none."""
    for name in _README_FILES:
        rel = posixpath.join(mod.path, name) if mod.path else name
        paragraph = _readme_paragraph(sources.text(rel))
        if paragraph:
            return paragraph, rel
    return "", ""


def _readme_paragraph(text: str) -> str:
    """The first prose paragraph of a README, its words on one line, or "" when it has none."""
    for block in re.split(r"\n\s*\n", text):
        lines = block.strip("\n").splitlines()
        if not lines or all(line.startswith(("    ", "\t")) for line in lines):  # an indented code block
            continue
        words = " ".join(block.split())
        if len(words) >= 20 and not any(_NOT_PROSE.match(line.strip()) for line in lines[:2]):
            return words
    return ""


def _purpose_source(origin: str, mod: Module) -> str:
    """How a page names the file its purpose was read from."""
    name = posixpath.basename(origin)
    if name in _README_FILES:
        return "README"
    if name in _PACKAGE_DOC_FILES or len(mod.files) == 1:
        return "module docstring"
    return "docstring of the most-used file"


@dataclass
class _ModulePage:
    """One module's page while it is written: the inputs, the writer, and the values more than one section reads
    (symbol groups, calls across the module's boundary, dead-code verdicts), worked out once before any section runs."""

    mod: Module
    idx: _Index
    sources: _Sources
    history: History
    head_date: datetime | None
    documented: set[str]  # modules that get a page, so links to them resolve
    opts: DocsOptions
    writer: _PageWriter = field(init=False)
    file_paths: set[str] = field(init=False)
    callables: list[Node] = field(init=False)  # callables whose calls are traced
    untraced: list[Node] = field(init=False)  # symbols of a language whose calls are not traced
    calls_from: Counter[str] = field(init=False)  # calls into this module, per calling module
    calls_to: Counter[str] = field(init=False)  # calls out of this module, per called module
    dead: list[Node] = field(init=False)
    suspected: list[Node] = field(init=False)

    def __post_init__(self) -> None:
        symbols = self.mod.symbols
        self.writer = _PageWriter(page_path(self.mod.path))
        self.file_paths = {f.file_path for f in self.mod.files}
        self.callables = [s for s in symbols if s.kind in CALLABLE_KINDS and calls_traced(s)]
        self.untraced = [s for s in symbols if not calls_traced(s)]
        self.calls_from, self.calls_to = _cross_module_calls(self.mod, self.idx)
        self.dead = _with_verdict(symbols, "dead")
        self.suspected = _with_verdict(symbols, "suspected")

    @property
    def list_limit(self) -> int:
        """Items shown in a list of names (entry points, public API, imports, dead code): twice a table's rows."""
        return self.opts.top * 2

    def link_module(self, module: str) -> str:
        """A link to another module's page when it has one, else its name as code."""
        return self.writer.link(module) if module in self.documented else _code(module or "(root)")


def _meta(s: Node, key: str, default: Any = None) -> Any:
    """One metadata value of a symbol, whose metadata may be None."""
    return (s.metadata or {}).get(key, default)


def _with_verdict(symbols: list[Node], verdict: str) -> list[Node]:
    """The symbols the dead-code analysis gave ``verdict`` ("dead" or "suspected")."""
    # dead code rests on "no CALLS edge", which says nothing where calls are not traced (decisions/0006)
    return [s for s in symbols if _meta(s, "dead_status") == verdict and calls_traced(s)]


def _alive_reason(s: Node) -> str:
    return str(_meta(s, "alive_reason", ""))


#: The liveness reasons that make a symbol part of the module's public API.
_PUBLIC_REASONS = ("alive_public_api", "alive_exported")


def _declared_public(s: Node) -> bool:
    """For a symbol whose calls are not traced, and so has no liveness verdict: its own visibility, which a language
    plug-in sets, or else its name (a leading underscore is private)."""
    return _meta(s, "visibility", "private" if s.name.startswith("_") else "public") == "public"


def _public_symbols(p: _ModulePage) -> list[Node]:
    """The module's public functions and types, each group in module order: those whose liveness reason says public,
    then the untraced ones whose declared visibility is public."""
    public = [s for s in p.mod.symbols if s.kind != NodeKind.METHOD and _alive_reason(s).startswith(_PUBLIC_REASONS)]
    return public + [s for s in p.untraced if s.kind != NodeKind.METHOD and _declared_public(s)]


def _most_called_first(idx: _Index) -> Callable[[Node], tuple[int, str, int]]:
    """A sort key: the most distinct callers first, then by position."""
    return lambda s: (-len(idx.distinct_callers(s.id)), s.file_path, s.start_line or 0)


def _symbol_at(s: Node, idx: _Index) -> str:
    """How a list names a symbol: ``Class.method`` and where it is defined, both as code."""
    return f"{_code(_display(s, idx))} ({_code(_loc(s))})"


def _and_more(w: _PageWriter, total: int, limit: int) -> None:
    """The last line of a list cut at ``limit`` items, when it was cut."""
    if total > limit:
        w.add(f"- … and {total - limit} more")


def _kinds_note(symbols: list[Node]) -> str:
    """`` (3 class, 12 function)``: how many symbols of each kind, or nothing for no symbols."""
    kinds = Counter(str(s.kind) for s in symbols)
    return " (" + ", ".join(f"{v} {k.lower()}" for k, v in sorted(kinds.items())) + ")" if kinds else ""


def _routes_into(mod: Module, idx: _Index) -> list[tuple[Node, Node, bool]]:
    """(route, handler, whether it only may be so) for each route whose handler is in the module, sorted by route name."""
    sym_ids = {s.id for s in mod.symbols}
    return sorted((route for route in idx.routes if route[1].id in sym_ids), key=lambda route: route[0].name)


def _cross_module_calls(mod: Module, idx: _Index) -> tuple[Counter[str], Counter[str]]:
    """Calls into the module per calling module, and calls out of it per called module. Calls inside the module, and
    calls to or from a node that is in no module, are not counted."""
    calls_from: Counter[str] = Counter()
    calls_to: Counter[str] = Counter()

    def count(tally: Counter[str], node_id: str) -> None:
        other = idx.module_of(node_id)
        if other is not None and other != mod.path:
            tally[other] += 1

    for s in mod.symbols:
        for e in idx.calls_in.get(s.id, ()):
            count(calls_from, e.source_id)
        for e in idx.calls_out.get(s.id, ()):
            count(calls_to, e.target_id)
    for f in mod.files:  # module-level calls are sourced at the File node
        for e in idx.calls_out.get(f.id, ()):
            count(calls_to, e.target_id)
    return calls_from, calls_to


def _external_imports(mod: Module, idx: _Index) -> Counter[str]:
    """How often the module's files import each module from outside the repository."""
    found: Counter[str] = Counter()
    for f in mod.files:
        for e in idx.imports_out.get(f.id, ()):
            target = idx.graph.get_node(e.target_id)
            if target is not None and target.kind == NodeKind.EXTERNAL_MODULE:
                found[target.name] += 1
    return found


def _test_files_calling(mod: Module, idx: _Index) -> dict[str, set[str]]:
    """Each test file that calls the module directly, with the module's symbols it calls."""
    by_file: dict[str, set[str]] = defaultdict(set)
    for s in mod.symbols:
        for e in idx.calls_in.get(s.id, ()):
            caller = idx.graph.get_node(e.source_id) if e.source_id in idx.test_nodes else None
            if caller is not None:
                by_file[caller.file_path].add(s.id)
    return by_file


def _coupled_pairs(idx: _Index, file_paths: set[str]) -> list[tuple[int, float, str, str]]:
    """(commits together, Jaccard score, file, file) for each co-change edge with an end in ``file_paths``."""
    pairs = []
    for e in idx.coupled:
        a, b = idx.graph.get_node(e.source_id), idx.graph.get_node(e.target_id)
        if a is not None and b is not None and (a.file_path in file_paths or b.file_path in file_paths):
            count = int(e.metadata.get("co_change_count", 0) or 0)
            pairs.append((count, float(e.metadata.get("jaccard_score", 0) or 0), a.file_path, b.file_path))
    return pairs


# ── page sections: each is named after its heading, and writes its lines and facts in page order

def _header(p: _ModulePage) -> None:
    """The title, a warning where calls are not traced, and the module's purpose with the file it was read from."""
    w = p.writer
    w.add(f"# {p.mod.title}", "")
    if p.untraced:
        langs = ", ".join(sorted({str(_meta(s, "language") or "this language") for s in p.untraced}))
        w.add(f"_Calls are not traced for {langs} yet, so callers, the call map and test reach leave out its "
              f"{len(p.untraced)} symbol(s)._", "")
    purpose, origin = _module_purpose(p.mod, p.sources, p.idx)
    if not purpose:
        w.add("_No package docstring. The file summaries below come from each file's own docstring._", "")
        return
    w.add(f"> {_one_line(purpose, 400)}", ">", f"> — {_purpose_source(origin, p.mod)}, `{origin}`", "")
    w.facts.append({"t": "doc", "path": origin, "text": _one_line(purpose, 400)})


def _at_a_glance(p: _ModulePage) -> None:
    """The counts table: files, symbols, calls across the module's boundary, test reach and dead code."""
    w, mod = p.writer, p.mod
    total_lines = sum(f.line_count or 0 for f in mod.files)
    w.add(
        "| | |",
        "|---|---|",
        f"| Files | {len(mod.files)} ({total_lines:,} lines) |",
        f"| Symbols | {len(mod.symbols)}{_kinds_note(mod.symbols)} |",
        f"| Calls in from other modules | {sum(p.calls_from.values())} from {len(p.calls_from)} module(s) |",
        f"| Calls out to other modules | {sum(p.calls_to.values())} to {len(p.calls_to)} module(s) |",
    )
    if not mod.is_test and (p.callables or not p.untraced):
        reached = [s for s in p.callables if s.id in p.idx.reached_by_tests]
        pct = f" ({100 * len(reached) / len(p.callables):.0f}%)" if p.callables else ""
        w.add(f"| Callables reached from tests (static estimate) | {len(reached)} of {len(p.callables)}{pct} |")
    w.add(f"| Dead / suspected | {len(p.dead)} / {len(p.suspected)} |", "")
    w.facts += [
        {"t": "count", "key": "files", "module": mod.path, "value": len(mod.files)},
        {"t": "count", "key": "symbols", "module": mod.path, "value": len(mod.symbols)},
    ]


def _files(p: _ModulePage) -> None:
    """One row per file: its length, its symbols, and the first paragraph of its docstring on one line."""
    w = p.writer
    w.add("## Files", "", "| File | Lines | Symbols | Summary |", "|---|---:|---:|---|")
    per_file = Counter(s.file_path for s in p.mod.symbols)
    for f in p.mod.files:
        summary = _one_line(p.sources.module_doc(f.file_path), 120)
        w.add(f"| {_code(posixpath.basename(f.file_path))} | {f.line_count or 0} | {per_file.get(f.file_path, 0)} | {_md(summary)} |")
    w.add("")


def _entry_points(p: _ModulePage) -> None:
    """The routes the module handles, then the symbols a framework calls (their decorator says how)."""
    w, idx = p.writer, p.idx
    routes = _routes_into(p.mod, idx)
    framework = [s for s in p.mod.symbols if _alive_reason(s).startswith("alive_framework")]
    if not (routes or framework):
        return
    limit = p.list_limit
    w.add("## Entry points", "")
    for ep, h, only_may in routes[:limit]:
        w.add(f"- {_code(ep.name)} → {'possibly ' if only_may else ''}{_code(_display(h, idx))} ({_code(_loc(h))})")
        w.facts.append(_sym_fact(h, idx, "entry"))
    for s in framework[:limit]:
        deco = _alive_reason(s).split(":", 1)[-1].strip()
        w.add(f"- {_code(_display(s, idx))} — {_code(_one_line(deco, 80))} ({_code(_loc(s))})")
        w.facts.append(_sym_fact(s, idx, "entry"))
    _and_more(w, len(framework), limit)
    w.add("")


def _public_api(p: _ModulePage) -> None:
    """The module's public functions and types (not methods), most-called first."""
    public = _public_symbols(p)
    if not public:
        return
    w, idx = p.writer, p.idx
    public.sort(key=lambda s: (-len(idx.distinct_callers(s.id)), s.name))
    shown = public[: p.list_limit]
    more = f", … and {len(public) - len(shown)} more" if len(public) > len(shown) else ""
    w.add(f"## Public API ({len(public)} symbols)", "", ", ".join(_code(s.name) for s in shown) + more, "")
    w.facts += [_sym_fact(s, idx, "public") for s in shown]


def _key_types(p: _ModulePage) -> None:
    """The types other code refers to most, with their bases, method counts and summaries."""
    types = [s for s in p.mod.symbols if s.kind in TYPE_KINDS]
    if not types:
        return
    w, idx = p.writer, p.idx
    scored = sorted(types, key=lambda c: (-len(idx.class_referrers(c.id)), c.file_path, c.start_line or 0))
    w.add("## Key types", "", "| Type | Defined at | Used by | Methods | Summary |", "|---|---|---:|---:|---|")
    for c in scored[: p.opts.top]:
        bases = _meta(c, "base_classes") or []
        name = c.name + (f"({', '.join(bases[:3])})" if bases else "")
        w.add(f"| {_code(name)} | {_code(_loc(c))} | {len(idx.class_referrers(c.id))} | {len(idx.children.get(c.id, ()))} | {_md(_one_line(c.docstring, 110))} |")
        w.facts.append(_sym_fact(c, idx, "types"))
    w.add("")


def _most_called(p: _ModulePage) -> None:
    """The callables with the most distinct callers, and how many of those callers are in other modules."""
    w, idx = p.writer, p.idx
    ranked = [s for s in sorted(p.callables, key=_most_called_first(idx)) if idx.distinct_callers(s.id)][: p.opts.top]
    if not ranked:
        return
    w.add("## Most-called functions", "", "| Function | Defined at | Callers | From other modules | Summary |", "|---|---|---:|---:|---|")
    for s in ranked:
        callers = idx.distinct_callers(s.id)
        outside = sum(1 for c in callers if idx.module_of(c) != p.mod.path)
        w.add(f"| {_code(_display(s, idx))} | {_code(_loc(s))} | {len(callers)} | {outside} | {_md(_one_line(s.docstring, 100))} |")
        w.facts.append(_sym_fact(s, idx, "called"))
    w.add("")


def _call_map(p: _ModulePage) -> None:
    """A Mermaid diagram of the module's most connected symbols and its busiest links to other modules."""
    diagram = _call_map_diagram(p.mod, p.idx, p.opts.call_map_size, p.writer)
    if not diagram:
        return
    shown = sum(1 for ln in diagram if re.match(r"\s+n\d+\[", ln))
    p.writer.add("## Call map", "", f"The {shown} most connected symbols of this module (calls inside the module count double), "
                 "the calls between them, and the busiest links to other modules (dotted; labels count call sites).", "",
                 "```mermaid", *diagram, "```", "")


def _dependencies(p: _ModulePage) -> None:
    """The modules this one calls and is called from (linked when they have a page), and its imports from outside
    the repository."""
    w, top = p.writer, p.opts.top
    external = _external_imports(p.mod, p.idx)
    if p.calls_to or p.calls_from or external:
        w.add("## Dependencies", "")
    if p.calls_to:
        w.add("**Calls into:** " + ", ".join(f"{p.link_module(m)} ({n})" for m, n in p.calls_to.most_common(top)), "")
    if p.calls_from:
        w.add("**Called from:** " + ", ".join(f"{p.link_module(m)} ({n})" for m, n in p.calls_from.most_common(top)), "")
    if external:
        ranked = sorted(external.items(), key=lambda kv: (-kv[1], kv[0]))[: p.list_limit]
        w.add("**Imports (outside the repo):** " + ", ".join(f"{_code(n)} ({c})" for n, c in ranked), "")


def _tests(p: _ModulePage) -> None:
    """The test files that call the module directly, then the public callables no test reaches (``_untested``).
    Not for a test module, nor for one without traced callables."""
    if p.mod.is_test or not p.callables:
        return
    w = p.writer
    by_test_file = _test_files_calling(p.mod, p.idx)
    w.add("## Tests", "")
    if not by_test_file:
        w.add("_No test calls this module directly._", "")
    else:
        w.add("Test files that call this module directly (distinct symbols called):", "")
        for tf, called in sorted(by_test_file.items(), key=lambda kv: (-len(kv[1]), kv[0]))[: p.opts.top]:
            w.add(f"- {_code(tf)} ({len(called)})")
        w.add("")
    _untested(p)


def _untested(p: _ModulePage) -> None:
    """The end of the Tests section: public callables that no test reaches by the static estimate, most-called
    first. Only ``_tests`` calls it, after its own checks."""
    w, idx, top = p.writer, p.idx, p.opts.top
    untested = [s for s in p.callables if s.id not in idx.reached_by_tests and not s.name.startswith("_")]
    if not untested:
        return
    untested.sort(key=_most_called_first(idx))
    w.add(f"Public callables no test reaches ({len(untested)}; static estimate: calls, methods of classes the tests "
          "build, overrides, and unique names the tests mention):", "")
    for s in untested[:top]:
        w.add(f"- {_symbol_at(s, idx)}")
        w.facts.append(_sym_fact(s, idx, "untested"))
    _and_more(w, len(untested), top)
    w.add("")


def _dead_code(p: _ModulePage) -> None:
    """The symbols marked dead, then those suspected, each with the reason the dead-code analysis gives."""
    if not (p.dead or p.suspected):
        return
    w, idx, limit = p.writer, p.idx, p.list_limit
    w.add("## Dead code", "")
    for label, verdict, rows in (("Dead (no live caller)", "dead", p.dead),
                                 ("Suspected (check before deleting)", "suspected", p.suspected)):
        if not rows:
            continue
        w.add(f"**{label}:**", "")
        for s in rows[:limit]:
            w.add(f"- {_symbol_at(s, idx)}: {_md(_one_line(str(_meta(s, 'dead_reason', '')), 120))}")
            w.facts.append(_sym_fact(s, idx, verdict))
        _and_more(w, len(rows), limit)
        w.add("")


def _change_coupling(p: _ModulePage) -> None:
    """The file pairs, one of them in this module, that git history shows changing together most."""
    pairs = _coupled_pairs(p.idx, p.file_paths)
    if not pairs:
        return
    w = p.writer
    w.add("## Change coupling", "", "Files that change together in git history:", "")
    for count, jac, a, b in sorted(pairs, key=lambda pair: (-pair[0], -pair[1], pair[2], pair[3]))[: p.opts.top]:
        w.add(f"- {_code(a)} ↔ {_code(b)}: {count} commits together (Jaccard {jac:.2f})")
    w.add("")


def _owners_and_changes(p: _ModulePage) -> None:
    """Who shaped this module, and why: owners and the latest changes, from the commits that touched its files."""
    touching = _touching(p.history, p.file_paths)
    if touching:
        _history_section(p.writer, p.mod, touching, p.head_date, p.history, top=HISTORY_ROWS)


#: The sections of a module page, in the order a reader meets them. Each writes its lines, and its facts in the order
#: it states them, so docs.json lists facts in page order.
_SECTIONS: tuple[Callable[[_ModulePage], None], ...] = (
    _header, _at_a_glance, _files, _entry_points, _public_api, _key_types, _most_called, _call_map,
    _dependencies, _tests, _dead_code, _change_coupling, _owners_and_changes,
)


def _write_module_page(
    mod: Module,
    idx: _Index,
    sources: _Sources,
    history: History,
    head_date: datetime | None,
    documented: set[str],
    opts: DocsOptions,
) -> _PageWriter:
    """The page of one module: each of ``_SECTIONS`` in turn."""
    page = _ModulePage(mod, idx, sources, history, head_date, documented, opts)
    for section in _SECTIONS:
        section(page)
    return page.writer


def _pr_of(c: Commit, prs: dict[str, int]) -> int | None:
    """A squash merge names its PR in the subject ("... (#34)"); otherwise the first-parent merge does."""
    # The `why` tool's rule, imported rather than copied, so a page and `code-intel why` read a subject alike.
    from code_intel.advanced.why import _SQUASH_PR

    squash = _SQUASH_PR.search(c.subject)
    return int(squash.group(1)) if squash else prs.get(c.sha)


def _commit_why(c: Commit, prs: dict[str, int]) -> tuple[str, list[str]]:
    """The first reason a commit's message states, and its PR then issue references. The rules are the `why`
    tool's, so a page and `code-intel why` agree on a commit."""
    # Imported here, not at the top: only pages with git history need the `why` module.
    from code_intel.advanced.why import parse_refs, reasons

    found = reasons(c.subject, c.body, limit=1)
    pr = _pr_of(c, prs)
    refs = [r for r in parse_refs(f"{c.subject}\n{c.body}") if r != f"#{pr}"]
    return (found[0] if found else ""), ([f"PR #{pr}"] if pr else []) + refs


def _quoted(text: str, limit: int) -> str:
    """A sentence quoted from a commit message, for a table cell or a blockquote. A message is free text: escape
    ``<`` so that "a List<str> here" is not read as an HTML tag and dropped by the renderer."""
    return _md(_one_line(text, limit)).replace("<", "&lt;")


def _commit_fact(mod: Module, c: Commit, role: str, reason: str, prs: dict[str, int]) -> dict[str, Any]:
    return {"t": "history", "module": mod.path, "sha": c.sha, "role": role, "reason": reason, "pr": _pr_of(c, prs)}


def _touching(history: History, file_paths: set[str]) -> list[Commit]:
    return [c for c in history.commits if any(f in file_paths for f in c.files)]


def _shown(touching: list[Commit], complete: bool, top: int) -> tuple[Commit | None, list[Commit]]:
    """The commit that introduced the module (only when the history was read to its start) and the latest ``top``
    changes that are not mechanical. One function, so the PR lookup and the page show the same commits."""
    from code_intel.advanced.why import is_mechanical

    first = touching[-1] if complete and touching else None  # none touches a folder that is not committed yet
    return first, list(itertools.islice((c for c in touching if not is_mechanical(c.subject)), top))


def _history_section(
    w: _PageWriter, mod: Module, touching: list[Commit], head_date: datetime | None, history: History, top: int
) -> None:
    """Owners, the commit that introduced the module, and the latest changes with the reasons their messages give.

    Everything printed is a function of the commits that touched the module, so a commit elsewhere in the repository
    leaves the section byte-identical (decisions/0013). The owner weights do use HEAD's date, but moving it scales
    every author's weight by the same factor (0.5 ** (days / 180)), so the ranking does not change with it.
    Mechanical commits are left out of the table, as `code-intel why` folds them.
    """
    w.add("## Owners and recent changes", "", _owners_line(touching, head_date), "")
    first, rows = _shown(touching, history.complete, top)
    if first is not None:  # with a shallow or truncated history the oldest commit read did not add the module
        _introduced(w, mod, first, history.prs)
    if rows:
        _changes_table(w, mod, rows, history.prs)
    w.facts.append({"t": "count", "key": "commits_touching", "module": mod.path, "value": len(touching)})


def _owners_line(touching: list[Commit], head_date: datetime | None) -> str:
    """The three most active authors, each commit weighted by half every 180 days before HEAD."""
    weight: dict[str, float] = defaultdict(float)
    count: Counter[str] = Counter()
    last: dict[str, str] = {}
    for c in touching:
        age = _age_days(c.date, head_date) if head_date else 0.0
        weight[c.author] += math.pow(0.5, age / 180.0)
        count[c.author] += 1
        last.setdefault(c.author, c.date[:10])
    owners = sorted(weight, key=lambda a: (-weight[a], a))[:3]
    if not owners:
        return "None of the commits read touches this module."
    named = ", ".join(f"{_md(a)} ({count[a]} commits, last {last[a]})" for a in owners)
    return f"Most active authors (commits, weighted toward the last six months): {named}."


def _introduced(w: _PageWriter, mod: Module, first: Commit, prs: dict[str, int]) -> None:
    reason, refs = _commit_why(first, prs)
    tail = f" ({', '.join(refs)})" if refs else ""
    w.add(f"Introduced in {_code(first.sha[:9])} on {first.date[:10]}: {_md(_one_line(first.subject, 100))}{tail}.")
    if reason:
        w.add(f"> {_quoted(reason, 220)}")
    w.add("")
    w.facts.append(_commit_fact(mod, first, "introduced", reason, prs))


def _changes_table(w: _PageWriter, mod: Module, rows: list[Commit], prs: dict[str, int]) -> None:
    w.add("| Commit | Date | Subject | Why |", "|---|---|---|---|")
    for c in rows:
        reason, refs = _commit_why(c, prs)
        why = "; ".join(x for x in (_md(", ".join(refs)), _quoted(reason, 140) if reason else "") if x)
        w.add(f"| {_code(c.sha[:9])} | {c.date[:10]} | {_md(_one_line(c.subject, 90))} | {why} |")
        w.facts.append(_commit_fact(mod, c, "changed", reason, prs))
    w.add("")


def _call_map_diagram(mod: Module, idx: _Index, size: int, w: _PageWriter) -> list[str]:
    """Mermaid flowchart: the module's most connected symbols grouped by file, plus the busiest external links."""
    cands = [s for s in mod.symbols if (s.kind in CALLABLE_KINDS or s.kind == NodeKind.CLASS) and calls_traced(s)]
    if not cands:
        return []
    ids = {s.id for s in mod.symbols}

    def degree(s: Node) -> int:
        internal_out = {e.target_id for e in idx.calls_out.get(s.id, ()) if e.target_id in ids and e.target_id != s.id}
        callers = idx.distinct_callers(s.id) - {s.id}
        internal_in = sum(1 for c in callers if c in ids)
        return 2 * (len(internal_out) + internal_in) + min(len(callers) - internal_in, 5)

    chosen = [s for s in sorted(cands, key=lambda s: (-degree(s), s.file_path, s.start_line or 0)) if degree(s) > 0][:size]
    if len(chosen) < 2:
        return []
    key = {s.id: f"n{i}" for i, s in enumerate(chosen)}
    lines = ["flowchart LR"]
    by_file: dict[str, list[Node]] = defaultdict(list)
    for s in chosen:
        by_file[s.file_path].append(s)
    for fi, (fp, syms) in enumerate(sorted(by_file.items())):
        lines.append(f'  subgraph f{fi}["{_mermaid_label(posixpath.basename(fp))}"]')
        for s in syms:
            suffix = "()" if s.kind in CALLABLE_KINDS else ""
            lines.append(f'    {key[s.id]}["{_mermaid_label(_display(s, idx) + suffix)}"]')
        lines.append("  end")
    seen: set[tuple[str, str]] = set()
    for s in chosen:
        for e in idx.calls_out.get(s.id, ()):
            if e.target_id in key and e.target_id != s.id and (s.id, e.target_id) not in seen:
                seen.add((s.id, e.target_id))
                lines.append(f"  {key[s.id]} --> {key[e.target_id]}")
                w.facts.append({"t": "edge", "type": "CALLS", "src": s.id, "dst": e.target_id, "path": idx.graph.get_node(s.id).file_path if idx.graph.get_node(s.id) else "", "line": e.metadata.get("call_line")})
    inbound: Counter[tuple[str, str]] = Counter()
    outbound: Counter[tuple[str, str]] = Counter()
    for s in chosen:
        for e in idx.calls_in.get(s.id, ()):
            m = idx.module_of(e.source_id)
            if m is not None and m != mod.path:
                inbound[(m, s.id)] += 1
        for e in idx.calls_out.get(s.id, ()):
            m = idx.module_of(e.target_id)
            if m is not None and m != mod.path:
                outbound[(m, s.id)] += 1
    ext_key: dict[str, str] = {}

    def ext(m: str) -> str:
        if m not in ext_key:
            ext_key[m] = f"m{len(ext_key)}"
            lines.append(f'  {ext_key[m]}(["{_mermaid_label(m or "(root)")}"])')
        return ext_key[m]

    for (m, sid), n in sorted(inbound.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
        lines.append(f"  {ext(m)} -. {n} .-> {key[sid]}")
    for (m, sid), n in sorted(outbound.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
        lines.append(f"  {key[sid]} -. {n} .-> {ext(m)}")
    return lines


# ── index page ───────────────────────────────────────────────────────────────────────────────────


def _module_edges(idx: _Index) -> Counter[tuple[str, str]]:
    edges: Counter[tuple[str, str]] = Counter()
    for src, outs in idx.calls_out.items():
        ms = idx.module_of(src)
        if ms is None:
            continue
        for e in outs:
            mt = idx.module_of(e.target_id)
            if mt is not None and mt != ms:
                edges[(ms, mt)] += 1
    return edges


def _write_index(
    repo_name: str,
    head: str,
    idx: _Index,
    sources: _Sources,
    documented: list[Module],
    opts: DocsOptions,
) -> _PageWriter:
    w = _PageWriter("index.md")
    top = opts.top
    w.add(f"# {repo_name}: code map", "")
    w.add(
        "Generated by `code-intel docs` from the code graph" + (f" at commit `{head[:12]}`" if head else "") + ". "
        "Every line is copied from the code (docstrings) or computed from the graph; no LLM wrote it. "
        "Regenerate with `code-intel build` then `code-intel docs`.",
        "",
    )
    kinds = Counter(str(n.kind) for n in idx.symbols.values())
    non_test = [m for m in idx.modules.values() if not m.is_test]
    callables = [n for n in idx.symbols.values() if n.kind in CALLABLE_KINDS and calls_traced(n) and not is_test_path(n.file_path)]
    reached = sum(1 for n in callables if n.id in idx.reached_by_tests)
    dead = sum(1 for n in idx.symbols.values() if (n.metadata or {}).get("dead_status") == "dead")
    suspected = sum(1 for n in idx.symbols.values() if (n.metadata or {}).get("dead_status") == "suspected")
    n_calls = sum(len(v) for v in idx.calls_out.values())
    w.add(
        "| | |",
        "|---|---|",
        f"| Source files | {len(idx.source_files)} in {len(idx.modules)} folders ({len(non_test)} non-test) |",
        f"| Symbols | {len(idx.symbols)} (" + ", ".join(f"{v} {k.lower()}" for k, v in sorted(kinds.items())) + ") |",
        f"| Call edges | {n_calls} |",
        f"| Non-test callables reached from tests (static estimate) | {reached} of {len(callables)}" + (f" ({100 * reached / len(callables):.0f}%)" if callables else "") + " |",
        f"| Dead / suspected symbols | {dead} / {suspected} |",
        "",
    )
    w.facts.append({"t": "count", "key": "source_files", "module": None, "value": len(idx.source_files)})

    # module map
    sizes = {m.path: len(m.symbols) for m in documented}
    all_edges = _module_edges(idx)
    linked = {a for a, _ in all_edges} | {b for _, b in all_edges}
    big = sorted((m for m in documented if not m.is_test and m.path in linked), key=lambda m: (-sizes[m.path], m.path))[:15]
    big_set = {m.path for m in big}
    edges = [(k, v) for k, v in all_edges.items() if k[0] in big_set and k[1] in big_set]
    edges.sort(key=lambda kv: (-kv[1], kv[0]))
    if len(big) >= 2 and edges:
        key = {m.path: f"m{i}" for i, m in enumerate(big)}
        lines = ["flowchart LR"]
        for m in big:
            lines.append(f'  {key[m.path]}["{_mermaid_label(m.title)}<br/>{sizes[m.path]} symbols"]')
        for (a, b), n in edges[:30]:
            lines.append(f"  {key[a]} -- {n} --> {key[b]}")
        w.add("## Module map", "", f"The {len(big)} largest modules and the calls between them (edge labels count call sites).", "",
              "```mermaid", *lines, "```", "")

    # modules table
    w.add("## Modules", "", "| Module | Files | Symbols | Dead | Purpose |", "|---|---:|---:|---:|---|")
    for m in sorted(documented, key=lambda m: m.path):
        purpose, _ = _module_purpose(m, sources, idx)
        d = sum(1 for s in m.symbols if (s.metadata or {}).get("dead_status") == "dead")
        w.add(f"| {w.link(m.path, m.title)} | {len(m.files)} | {len(m.symbols)} | {d} | {_md(_one_line(purpose, 100))} |")
    skipped = [m for m in idx.modules.values() if m not in documented]
    if skipped:
        tests = sum(1 for m in skipped if m.is_test and m.symbols)
        empty = sum(1 for m in skipped if not m.symbols)
        other = len(skipped) - tests - empty
        parts = [f"{tests} test folder(s) (`--include-tests` adds them)"] if tests else []
        parts += [f"{empty} folder(s) with no symbols"] if empty else []
        parts += [f"{other} folder(s) outside `--module`"] if other else []
        w.add("", "Not documented: " + ", ".join(parts) + ".")
    w.add("")

    # entry points
    eps: list[tuple[str, Node, bool]] = []
    for ep, h, only_may in idx.routes:
        if not is_test_path(h.file_path):
            eps.append((ep.name, h, only_may))
    for n in idx.symbols.values():
        reason = str((n.metadata or {}).get("alive_reason", ""))
        if reason.startswith("alive_framework") and not is_test_path(n.file_path):
            eps.append((reason.split(":", 1)[-1].strip(), n, False))
    if eps:
        eps.sort(key=lambda p: (p[1].file_path, p[1].start_line or 0))
        w.add(f"## Entry points ({len(eps)})", "", "| Entry | Handler | Defined at |", "|---|---|---|")
        for label, h, only_may in eps[: top * 2]:
            w.add(f"| {_code(_one_line(label, 70))} | {'possibly ' if only_may else ''}{_code(_display(h, idx))} | {_code(_loc(h))} |")
            w.facts.append(_sym_fact(h, idx, "entry"))
        if len(eps) > top * 2:
            w.add("", f"… and {len(eps) - top * 2} more; see the module pages.")
        w.add("")

    # hubs
    hubs = sorted(
        (n for n in idx.symbols.values() if n.kind in CALLABLE_KINDS | {NodeKind.CLASS} and not is_test_path(n.file_path)),
        key=lambda n: (-len(idx.distinct_callers(n.id)), n.file_path, n.start_line or 0),
    )
    hubs = [n for n in hubs if idx.distinct_callers(n.id)][: top + 5]
    if hubs:
        w.add("## Most-called symbols", "", "Change these with care: the most callers depend on them.", "",
              "| Symbol | Module | Callers | Defined at |", "|---|---|---:|---|")
        for n in hubs:
            m = module_of_path(n.file_path)
            w.add(f"| {_code(_display(n, idx))} | {w.link(m) if any(d.path == m for d in documented) else _code(m)} | {len(idx.distinct_callers(n.id))} | {_code(_loc(n))} |")
            w.facts.append(_sym_fact(n, idx, "hubs"))
        w.add("")

    # third-party
    third: Counter[str] = Counter()
    for outs in idx.imports_out.values():
        for e in outs:
            t = idx.graph.get_node(e.target_id)
            if t is not None and t.kind == NodeKind.EXTERNAL_MODULE:
                third[t.name] += 1
    if third:
        w.add("## Imports from outside the repo", "", ", ".join(f"{_code(n)} ({c})" for n, c in sorted(third.items(), key=lambda kv: (-kv[1], kv[0]))[: top * 3]), "")

    # communities
    comms = [n for n in idx.graph.iter_nodes() if n.kind == NodeKind.COMMUNITY]
    comms.sort(key=lambda c: (-int((c.metadata or {}).get("member_count", 0) or 0), c.id))
    comms = [c for c in comms if int((c.metadata or {}).get("member_count", 0) or 0) >= 3][:top]
    if comms:
        w.add("## Communities", "", "Clusters of symbols that call each other more than the rest (Leiden on the call graph).", "",
              "| Community | Members | Main folders | Top symbols |", "|---|---:|---|---|")
        for c in comms:
            md = c.metadata or {}
            dirs = ", ".join(_code(d) for d in (md.get("directories") or [])[:3])
            syms = ", ".join(_code(s) for s in (md.get("top_symbols") or [])[:5])
            w.add(f"| {_md(c.name)} | {md.get('member_count', 0)} | {dirs} | {syms} |")
        w.add("")
    return w


# ── entry point ──────────────────────────────────────────────────────────────────────────────────


def _git_head(repo_root: Path) -> tuple[str, datetime | None]:
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%H%x1f%cI"], cwd=repo_root, capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "", None
    sha, _, date = out.partition("\x1f")
    try:
        return sha, datetime.fromisoformat(date)
    except ValueError:
        return sha, None


def select_modules(idx: _Index, opts: DocsOptions) -> list[Module]:
    mods = [m for m in idx.modules.values() if m.symbols and (opts.include_tests or not m.is_test)]
    if opts.only:
        prefixes = [p.strip("/") for p in opts.only]
        mods = [m for m in mods if any(p in ("", ".") or m.path == p or m.path.startswith(p + "/") for p in prefixes)]
    return sorted(mods, key=lambda m: m.path)


def _history_of(root: Path, files: list[str], max_commits: int, prefix: str = "") -> tuple[list[Commit], bool]:
    """The commits that changed ``files`` in the repository at ``root``, newest first and at most ``max_commits``, and
    whether that reaches back to the first of them (so the oldest one read is the one that added a module)."""
    commits = read_git_history(root, max_commits, prefix, _pathspecs(files)) if files else []
    return commits, len(commits) < max_commits and not _is_shallow(root)


def _split_frontend(files: list[str], has_frontend: bool) -> tuple[list[str], list[str]]:
    """The documented files of the repository itself, and those of the frontend repository mounted at
    ``frontend/`` relative to its own root. Without a frontend repository, ``frontend/`` is an ordinary folder."""
    if not has_frontend:
        return files, []
    own = [f for f in files if not f.startswith(FRONTEND_MOUNT)]
    return own, [f.removeprefix(FRONTEND_MOUNT) for f in files if f.startswith(FRONTEND_MOUNT)]


def _read_history(repo_root: Path, opts: DocsOptions, mods: list[Module]) -> tuple[History, set[str]]:
    """The commits that changed the documented files (a frontend repository's too, its paths prefixed), whether that
    history is complete, and the shas of ``repo_root``'s own commits: the only ones whose PR is looked up.

    Only commits that change documented code count against ``max_commits``. A commit elsewhere, such as a README edit
    or the committed docs themselves, then never pushes one out of a full window and changes the pages.
    """
    if not opts.git:
        return History(), set()
    own_files, fe_files = _split_frontend([f.file_path for m in mods for f in m.files], opts.frontend_root is not None)
    own, complete = _history_of(repo_root, own_files, opts.max_commits)
    if opts.frontend_root is None:
        return History(commits=own, complete=complete), {c.sha for c in own}
    fe, fe_complete = _history_of(opts.frontend_root, fe_files, opts.max_commits, prefix=FRONTEND_MOUNT)
    commits = sorted(own + fe, key=lambda c: c.date, reverse=True)
    return History(commits=commits, complete=complete and fe_complete), {c.sha for c in own}


def _merge_prs_for_pages(repo_root: Path, history: History, mods: list[Module], own: set[str]) -> dict[str, int]:
    """PR numbers for every commit the pages will show, in one batch: one ``git name-rev`` for all pages rather than
    one per page. Only ``repo_root``'s own commits are asked about (a frontend checkout has its own history)."""
    from code_intel.advanced.why import merge_prs

    shas: set[str] = set()
    for m in mods:
        first, rows = _shown(_touching(history, {f.file_path for f in m.files}), history.complete, HISTORY_ROWS)
        shas.update(c.sha for c in ([first] if first else []) + rows if c.sha in own)
    return merge_prs(repo_root, sorted(shas)) if shas else {}


class LinkedFolder(ValueError):
    """A folder of the docs is a link, so a page would be written where it leads."""


def generate_docs(
    graph: KnowledgeGraph, repo_root: Path, out_dir: Path, opts: DocsOptions | None = None, summarizer: Summarizer | None = None
) -> DocsResult:
    """Write ``index.md``, ``modules/<folder>.md`` and ``docs.json`` under *out_dir*; return what was written.

    Pages listed in a previous ``docs.json`` that are no longer generated are deleted (:func:`_is_our_page`); nothing else
    in *out_dir* is touched, and nothing outside it: :class:`LinkedFolder` when a folder of a page is a link.
    """
    opts = opts or DocsOptions()
    repo_root = Path(repo_root).resolve()
    out_dir = Path(out_dir)
    sources = _Sources(repo_root, opts.frontend_root)
    idx = _Index(graph, sources)
    head, head_date = _git_head(repo_root) if opts.git else ("", None)

    manifest_path = out_dir / MANIFEST_NAME
    old_manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except ValueError:
            old_manifest = {}
        old_manifest = old_manifest if isinstance(old_manifest, dict) else {}
    old_facts: dict[str, list[dict[str, Any]]] = {}
    for entry in old_manifest.get("pages", []) if isinstance(old_manifest.get("pages"), list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("page"), str):
            old_facts[entry["page"]] = entry.get("facts", [])

    mods = select_modules(idx, opts)
    documented = {m.path for m in mods}
    if linked := next((page for m in mods if _through_a_link(out_dir, page := page_path(m.path), folder=True)), None):
        raise LinkedFolder(str((out_dir / linked).parent))
    history, own = _read_history(repo_root, opts, mods)
    history.prs = _merge_prs_for_pages(repo_root, history, mods, own)
    pages: list[PageInfo] = []
    writes: dict[str, str] = {}
    for m in mods:
        w = _write_module_page(m, idx, sources, history, head_date, documented, opts)
        info = PageInfo(m.path, w.page, len(m.files), len(m.symbols), w.facts)
        target = out_dir / w.page
        old_text = target.read_text(encoding="utf-8") if target.is_file() else None
        writes[w.page] = _summarize(info, w.text(), old_text, old_facts.get(w.page), summarizer)
        pages.append(info)
    iw = _write_index(repo_root.name, head, idx, sources, mods, opts)
    stamp = head  # the commit the index names and docs.json records; the two always agree
    kept_commit = _commit_to_keep(old_manifest, head, writes, iw.page, out_dir)
    if kept_commit:  # the second render runs only when no module page changed, the one case it can save a commit in
        kept = _write_index(repo_root.name, kept_commit, idx, sources, mods, opts)
        if _same_on_disk(out_dir, {kept.page: kept.text()}):
            iw, stamp = kept, kept_commit
    writes[iw.page] = iw.text()
    pages.insert(0, PageInfo("", iw.page, len(idx.source_files), len(idx.symbols), iw.facts))

    removed = [page for page in sorted(old_facts.keys() - writes.keys()) if _is_our_page(out_dir, page)]
    added: list[str] = []
    changed: list[str] = []
    for rel, text in writes.items():
        target = out_dir / rel
        if not target.is_file():
            added.append(rel)
        elif target.read_text(encoding="utf-8") != text:
            changed.append(rel)
    added.sort()
    changed.sort()

    body = {
        "generator": "code-intel docs",
        "version": MANIFEST_VERSION,
        "repo": repo_root.name,
        "pages": [{"module": p.module, "page": p.page, "files": p.files, "symbols": p.symbols, "facts": p.facts} for p in pages],
    }
    # "commit" is the source commit the pages were last regenerated at. It moves only when a page or a fact moves,
    # so an unchanged docs folder stays byte-identical across commits (decisions/0008).
    same_facts = {k: v for k, v in old_manifest.items() if k not in ("commit", "graph")} == body
    result = DocsResult(out_dir, pages, manifest_path, removed, added, changed, dry_run=opts.dry_run)
    if opts.dry_run:
        return result

    for rel in removed:
        (out_dir / rel).unlink()
    for rel in added + changed:
        _write(out_dir / rel, writes[rel], dry_run=False, encoding="utf-8")
    if result.stale or not same_facts:
        manifest = {**body, "commit": stamp}
        text = json.dumps(manifest, indent=1, sort_keys=False, default=str) + "\n"
        _write(manifest_path, text, dry_run=False, encoding="utf-8")
    return result


def _is_our_page(out_dir: Path, page: str) -> bool:
    """Whether *page*, a name in ``docs.json``, is a module page that a former run wrote. That file is part of the repository,
    so it can name anything: only a name that :func:`page_path` gives counts, of a file behind no link, with the line that
    every module page has."""
    named = page.startswith("modules/") and page.endswith(".md") and posixpath.normpath(page) == page and "\\" not in page
    line = r"^\| Files \| \d+ \([\d,]+ lines\) \|$"
    try:
        if not named or _through_a_link(out_dir, page) or not (out_dir / page).is_file():
            return False
        return re.search(line, (out_dir / page).read_text(encoding="utf-8"), re.MULTILINE) is not None
    except (OSError, ValueError):  # not to be read, or no name that a file can have
        return False


def _through_a_link(out_dir: Path, page: str, folder: bool = False) -> bool:
    """Whether the way from *out_dir* to *page* (to its *folder*) goes through a link."""
    at = posixpath.dirname(page) if folder else page
    return os.path.realpath(out_dir / at) != os.path.join(os.path.realpath(out_dir), *at.split("/"))


def _same_on_disk(out_dir: Path, texts: dict[str, str]) -> bool:
    """True when every page in *texts* is already on disk with exactly that text."""
    return all((out_dir / rel).is_file() and (out_dir / rel).read_text(encoding="utf-8") == text for rel, text in texts.items())


def _commit_to_keep(old_manifest: dict[str, Any], head: str, pages: dict[str, str], index_page: str, out_dir: Path) -> str | None:
    """The commit the index already names, when HEAD moved but no module page did; None: stamp HEAD.

    That is a merge that touched no documented code, or the merge of the docs commit itself. Stamping HEAD there would
    change index.md on every commit, and a commit-the-docs job would then open a docs pull request after every merge,
    its own included (decisions/0008).
    """
    prev = old_manifest.get("commit")
    if not (head and isinstance(prev, str) and prev and prev != head):
        return None
    listed = old_manifest.get("pages")
    listed_pages = {e.get("page") for e in listed} if isinstance(listed, list) else set()
    return prev if listed_pages == {*pages, index_page} and _same_on_disk(out_dir, pages) else None


def load_graph(db: Path) -> KnowledgeGraph:
    """The in-memory graph saved next to *db* by ``code-intel build`` (``graph.pickle``)."""
    from code_intel.freshness.revisions import graph_dir

    pickle_path = graph_dir(db) / "graph.pickle"
    graph, _ = KnowledgeGraph.deserialize(pickle_path)
    return graph


def iter_page_texts(out_dir: Path) -> Iterable[tuple[str, str]]:
    manifest = json.loads((Path(out_dir) / MANIFEST_NAME).read_text())
    for p in manifest["pages"]:
        yield p["page"], (Path(out_dir) / p["page"]).read_text(encoding="utf-8")
