"""Design drift: a changed function that does a common job differently from how the rest of the repository does it.

For each added or modified Python function, :func:`check_design_drift` finds its SIBLINGS in the head graph: unchanged,
non-test functions that do the same kind of job. A function the change only moves (to another file, or whole into another
class or module) is the repository's code, not the change's, so it is not checked. A sibling is

- the same method in another class that shares a base class with this one (another implementation of one interface);
- a function registered the same way (the same decorator);
- a function that calls the same rarely-called functions of the repository (CALLS edges);
- a function with the same leading name word and mostly the same parameter names.
- a function whose code reads most like this one's (embedding neighbours, :mod:`code_intel.review.neighbours`; only
  with the optional local embedding model).

It then reads the PRACTICES of each sibling from its body (what it catches and raises, how it logs, which context
managers it enters, whether it validates its input early, where it reads configuration, whether it is async, which
functions it calls) and keeps the practices most siblings share. Whether a function is async is set by its caller, so
only siblings that share the caller (an interface method, a registration decorator) count for that one. A design note
says where the change departs from them:
a new function lacks the usual practice, or a modified function dropped it. Every note cites at least two sibling
sites. Nothing is hand-written: the usual way is mined from the repository under review, and the thresholds are
shares of the siblings found.
"""

from __future__ import annotations

import ast
import builtins
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review import neighbours
from code_intel.review.checks import Context, Index, class_bases, class_id_of, is_test_path, qual_of
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import Snapshot
from pipeline.languages.of_file import is_python
from pipeline.source import parse_python

MIN_SUPPORT = 2  # a practice needs at least this many siblings...
MAJORITY = 2 / 3  # ...and at least this share of them
MAX_SIBLINGS = 8
MAX_NOTES_PER_SYMBOL = 3
MAX_CITED = 3
_FUNCS = (NodeKind.FUNCTION, NodeKind.METHOD)
_LOG_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})
_PLAIN_DECORATORS = frozenset(
    {
        "staticmethod",
        "classmethod",
        "property",
        "abstractmethod",
        "cached_property",
        "wraps",
        "override",
        "overload",
        "setter",
        "getter",
        "deleter",
        "dataclass",
    }
)
_CONFIG_NAMES = frozenset({"settings", "config", "conf", "cfg", "configuration", "options", "env"})
_COMMON_CALLS = frozenset(dir(builtins)) | {"super"}
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
FAMILY_TEXT = {
    "errors": "error handling",
    "logging": "logging",
    "context": "sessions, transactions and locks",
    "validation": "input validation",
    "config": "configuration access",
    "async": "async style",
    "calls": "a shared step",
    "retries": "retries",
}


@dataclass(frozen=True)
class Practice:
    """One thing a function body does, as a comparable key: ``family`` groups keys for the message."""

    family: str
    key: str
    text: str  # how a reviewer reads it, e.g. "catches `ValueError`"


@dataclass
class Sibling:
    """A function that does the same kind of job, with the reasons it was picked (the evidence's fact)."""

    node: Node
    score: float
    why: list[str]
    shares_caller: bool = False  # the same interface method or registration decorator: the same code calls both


# --- reading practices from a body ------------------------------------------------------------------------------


def dotted(expr: ast.AST) -> str:
    """``a.b.c`` for a name or attribute chain (a call's function, a decorator); '' for anything else.

    A call inside the chain is kept: ``super().__init__``, ``logging.getLogger().info``; a call at the end is its function.
    """
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Call):
        inner = dotted(expr.func)
        return ".".join([inner + "()", *reversed(parts)]) if inner and parts else inner
    if isinstance(expr, ast.Name):
        parts.append(expr.id)
        return ".".join(reversed(parts))
    return ""


def call_key(name: str) -> str:
    """A callee as a practice key: ``self.x`` -> ``.x`` (each class has its own), otherwise the dotted name."""
    return "." + name.split(".", 1)[1] if name.startswith(("self.", "cls.")) else name


def own_nodes(fn: ast.AST):
    """The nodes of a function body, not descending into nested functions, classes or lambdas."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        yield n
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(n))


def _exc_names(handler: ast.ExceptHandler) -> list[str]:
    """The exception names an ``except`` clause catches ('' for a bare ``except:``)."""
    t = handler.type
    elts = t.elts if isinstance(t, ast.Tuple) else [t] if t is not None else []
    return [dotted(e).rsplit(".", 1)[-1] for e in elts] or [""]


def _call_practices(call: ast.Call) -> list[Practice]:
    """What one call says about the body: logging, config reads, and the callee itself."""
    name = dotted(call.func)
    if not name:
        return []
    head, _, last = name.rpartition(".")
    out: list[Practice] = []
    if last in _LOG_LEVELS and ("log" in head.lower() or head == "logging"):
        return [Practice("logging", f"log:{last}", f"log with `.{last}(...)`")]
    if name in ("os.getenv", "os.environ.get", "getenv"):
        out.append(Practice("config", "config:environ", "read configuration from the environment"))
    if last not in _COMMON_CALLS or head:
        out.append(Practice("calls", f"call:{call_key(name)}", f"call `{call_key(name)}(...)`"))
    return out


def _except_practices(n: ast.ExceptHandler) -> list[Practice]:
    """``except E:`` catches E (a bare ``except:`` catches everything)."""
    return [Practice("errors", f"catch:{e}", f"catch `{e}`" if e else "catch every exception") for e in _exc_names(n)]


def _raise_practices(n: ast.Raise) -> list[Practice]:
    """``raise E(...)`` raises E (a bare re-raise says nothing new)."""
    e = dotted(n.exc).rsplit(".", 1)[-1] if n.exc is not None else ""
    return [Practice("errors", f"raise:{e}", f"raise `{e}`")] if e else []


def _with_practices(n: ast.With | ast.AsyncWith) -> list[Practice]:
    """``with X(...):`` runs the block inside X (a session, a transaction, a lock)."""
    names = [dotted(i.context_expr) for i in n.items]
    return [Practice("context", f"with:{call_key(d)}", f"run inside `with {call_key(d)}`") for d in names if d]


def _environ_practices(n: ast.Subscript) -> list[Practice]:
    """``os.environ[...]`` reads configuration from the environment."""
    return [Practice("config", "config:environ", "read configuration from the environment")] if dotted(n.value) == "os.environ" else []


def _attribute_practices(n: ast.Attribute) -> list[Practice]:
    """``settings.X`` (or config, conf, ...) reads configuration through that object."""
    if isinstance(n.value, ast.Name) and n.value.id.lower() in _CONFIG_NAMES:
        return [Practice("config", f"config:{n.value.id}", f"read configuration through `{n.value.id}`")]
    return []


_READERS = {
    ast.ExceptHandler: _except_practices,
    ast.Raise: _raise_practices,
    ast.With: _with_practices,
    ast.AsyncWith: _with_practices,
    ast.Subscript: _environ_practices,
    ast.Attribute: _attribute_practices,
    ast.Call: _call_practices,
}


def _stmt_practices(n: ast.AST) -> list[Practice]:
    """Practices one statement or expression shows (except clauses, raises, ``with``, config reads, calls)."""
    reader = _READERS.get(type(n))
    return reader(n) if reader is not None else []


def _validates_early(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """The body's first statements (after a docstring) check the input and raise or return on a bad one."""
    body = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))][:3]
    return any(
        (isinstance(s, ast.If) and any(isinstance(x, (ast.Raise, ast.Return)) for x in s.body)) or isinstance(s, ast.Assert) for s in body
    )


def _header_practices(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[Practice, int]]:
    """What the def line and its first statements show: async, a retry decorator, an early input check."""
    out = []
    if isinstance(fn, ast.AsyncFunctionDef):
        out.append((Practice("async", "async", "be `async`"), fn.lineno))
    for d in fn.decorator_list:
        name = dotted(d)
        if any(w in name.lower() for w in ("retry", "backoff")):
            out.append((Practice("retries", f"retry:{name}", f"retry through `@{name}`"), d.lineno))
    if _validates_early(fn):
        out.append((Practice("validation", "validate-early", "check the input first and stop on a bad one"), fn.body[0].lineno))
    return out


def _body_practices(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[Practice, int]]:
    """What the body's own statements show (nested functions aside)."""
    nodes = list(own_nodes(fn))
    # the call of a `with` item or a `raise` is that statement's practice, not a separate "calls" one
    owned = {id(i.context_expr) for n in nodes if isinstance(n, (ast.With, ast.AsyncWith)) for i in n.items}
    owned |= {id(n.exc) for n in nodes if isinstance(n, ast.Raise) and n.exc is not None}
    return [(p, getattr(n, "lineno", fn.lineno)) for n in nodes if id(n) not in owned for p in _stmt_practices(n)]


def local_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """The function's parameters and the names its own body assigns (``self`` and ``cls`` aside)."""
    a = fn.args
    params = [*a.posonlyargs, *a.args, *a.kwonlyargs, *([a.vararg] if a.vararg else []), *([a.kwarg] if a.kwarg else [])]
    stored = {n.id for n in own_nodes(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    return ({p.arg for p in params} | stored) - {"self", "cls"}


def _on_a_local(p: Practice, local: set[str]) -> bool:
    """A call on a local object (``fh.write(...)``, a parameter's method): its name says nothing about the repository."""
    return p.family == "calls" and "." in p.key and p.key[len("call:") :].split(".", 1)[0] in local


def practices(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, tuple[Practice, int]]:
    """Every practice of one function (key -> the practice and the first line that shows it); a call on a local object
    is none (its receiver's name is the function's own choice)."""
    local = local_names(fn)
    found: dict[str, tuple[Practice, int]] = {}
    for p, line in _header_practices(fn) + _body_practices(fn):
        if not _on_a_local(p, local):
            found.setdefault(p.key, (p, line))
    return found


def is_stub(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """An interface declaration, not an implementation: only a docstring, ``pass``, ``...`` or ``raise NotImplementedError``."""
    for s in fn.body:
        if isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)):
            continue
        if isinstance(s, ast.Raise) and s.exc is not None and dotted(s.exc).endswith("NotImplementedError"):
            continue
        return False
    return True


# --- finding siblings --------------------------------------------------------------------------------------------


class Bodies:
    """Function ASTs of one snapshot, parsed once per file and found by the graph node's line span."""

    def __init__(self, snap: Snapshot) -> None:
        self.snap = snap
        self._by_file: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}

    def of(self, n: Node) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        """The ``def`` of node n: the function with n's name whose def line or first decorator is n's start line."""
        if n.file_path not in self._by_file:
            try:
                tree = parse_python("\n".join(self.snap.lines(n.file_path)))
            except (SyntaxError, ValueError):
                tree = ast.Module(body=[], type_ignores=[])
            self._by_file[n.file_path] = [x for x in ast.walk(tree) if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for f in self._by_file[n.file_path]:
            first = min([f.lineno] + [d.lineno for d in f.decorator_list])
            if f.name == n.name and n.start_line in (f.lineno, first):
                return f
        return None


def words(name: str) -> list[str]:
    """``get_user_by_id`` / ``getUserById`` -> ``['get', 'user', 'by', 'id']``."""
    return [w.lower() for w in _WORD.findall(name)]


def param_names(n: Node) -> set[str]:
    """The parameter names of a node's stored parameter string, ``self`` and ``cls`` aside."""
    raw = (n.parameters or "").strip("()")
    names = {p.split(":")[0].split("=")[0].strip(" *") for p in raw.split(",")}
    return {x for x in names if x and x not in ("self", "cls")}


def _decorators(n: Node) -> set[str]:
    """The registration decorators of a node (``@app.route(...)`` -> ``app.route``), plain ones aside."""
    out = set()
    for d in n.decorators or ():
        name = d.lstrip("@").split("(", 1)[0].strip()
        if name and name.rsplit(".", 1)[-1] not in _PLAIN_DECORATORS:
            out.add(name)
    return out


def _rare_callees(ix: Index, n: Node, hub_min: int) -> set[str]:
    """The repository functions n calls that are not hubs (a hub says nothing about the kind of job)."""
    return {
        e.target_id
        for e in ix.outgoing.get(n.id, [])
        if e.type == EdgeType.CALLS and e.target_id in ix.symbols and ix.fan_in(e.target_id) < hub_min
    }


def _class_family(ix: Index, cid: str, cls: Node, siblings: SiblingIndex) -> set[str]:
    """Classes that share an ancestor or name the same base, including an external one."""
    ancestors = ix.ancestors(cid)
    family = set(ancestors) | set(ix.descendants(cid))
    for ancestor in ancestors:
        family.update(ix.descendants(ancestor))
    for base in class_bases(cls):
        family.update(siblings.classes.get(base, ()))
    family.discard(cid)
    return family


def _interface_siblings(ix: Index, n: Node, siblings: SiblingIndex) -> list[Node]:
    """The same method in other classes that share a base class with n's class (in the repository or outside it)."""
    cid = class_id_of(n)
    cls = ix.nodes.get(cid) if cid else None
    if cid is None or cls is None:
        return []
    family = _class_family(ix, cid, cls, siblings)
    return [m for c in family if (m := ix.methods_of(c).get(n.name)) is not None]


@dataclass
class Profile:
    """What makes two functions do the same kind of job: registration decorators, rare callees, name word, parameters."""

    decorators: set[str]
    callees: set[str]
    word: list[str]
    params: set[str]

    @classmethod
    def of(cls, ix: Index, n: Node, hub_min: int) -> Profile:
        return cls(_decorators(n), _rare_callees(ix, n, hub_min), words(n.name)[:1], param_names(n))


def pair_reasons(a: Profile, b: Profile, qual: dict[str, str]) -> list[tuple[float, str, bool]]:
    """(score, reason, whether it means a shared caller) for each way function b does the same kind of job as a."""
    out = []
    shared_deco = a.decorators & b.decorators
    if shared_deco:
        out.append((2.0, f"same decorator `@{sorted(shared_deco)[0]}`", True))
    shared = a.callees & b.callees
    if len(shared) >= 2:
        names = ", ".join(f"`{qual[s]}`" for s in sorted(shared)[:3])
        out.append((1.0 + len(shared) / len(a.callees), f"calls the same functions: {names}", False))
    if a.word and b.word == a.word and a.params and len(a.params & b.params) / len(a.params | b.params) >= 0.5:
        out.append((1.0, f"same leading word `{a.word[0]}` and parameters", False))
    return out


class SiblingIndex:
    """Look up possible structural siblings before computing a function's full profile."""

    def __init__(self, ix: Index):
        self.functions: dict[str, Node] = {}
        self.classes: dict[str, list[str]] = defaultdict(list)
        self.decorators: dict[str, list[str]] = defaultdict(list)
        self.leading: dict[str, list[str]] = defaultdict(list)
        for node in ix.symbols.values():
            if node.kind == NodeKind.CLASS:
                for base in class_bases(node):
                    self.classes[base].append(node.id)
            elif node.kind in _FUNCS and not ix.is_test(node):
                self.functions[node.id] = node
                for key in _decorators(node):
                    self.decorators[key].append(node.id)
                for word in words(node.name)[:1]:
                    self.leading[word].append(node.id)

    @classmethod
    def of(cls, index: Index) -> SiblingIndex:
        """Lazily index one-shot reviews on the first target. A resident side is already indexed."""
        if index.siblings is None:
            index.siblings = cls(index)
        return index.siblings

    def related(self, ix: Index, profile: Profile) -> set[str]:
        """Every positive pair_reasons score needs a shared decorator, leading word or two distinct callees."""
        ids: set[str] = set()
        for decorator in profile.decorators:
            ids.update(self.decorators.get(decorator, ()))
        if profile.word and profile.params:
            ids.update(self.leading.get(profile.word[0], ()))
        if len(profile.callees) >= 2:
            # Use incoming edges directly. A recursive call also contributes to _rare_callees.
            for callee in profile.callees:
                ids.update(e.source_id for e in ix.incoming.get(callee, ()) if e.type == EdgeType.CALLS)
        return {sid for sid in ids if sid in self.functions}

    def embeddings(self, ctx: Context, n: Node, excluded: set[str]) -> list[tuple[Node, float]]:
        """The cosine cutoff and tie breaks depend on the entire original population in graph order."""
        if neighbours.embedder() is None:
            return []
        candidates = [m for sid, m in self.functions.items() if sid not in excluded]
        return neighbours.nearest(ctx.head, n, candidates)


def _profile(cache: dict[str, Profile], ix: Index, m: Node, hub_min: int) -> Profile:
    """m's profile, computed once per review."""
    if m.id not in cache:
        cache[m.id] = Profile.of(ix, m, hub_min)
    return cache[m.id]


def find_siblings(ctx: Context, n: Node, changed: set[str], profiles: dict[str, Profile] | None = None) -> list[Sibling]:
    """Up to MAX_SIBLINGS unchanged, non-test functions doing n's kind of job, strongest first.

    ``profiles`` caches each candidate's :class:`Profile` across the changed functions of one review."""
    cache = profiles if profiles is not None else {}
    ix = ctx.hix
    found: dict[str, Sibling] = {}

    def add(m: Node, score: float, why: str, caller: bool = False) -> None:
        s = found.setdefault(m.id, Sibling(m, 0.0, []))
        s.score += score
        s.why.append(why)
        s.shares_caller |= caller

    siblings = SiblingIndex.of(ix)
    excluded = changed | {n.id}
    for m in _interface_siblings(ix, n, siblings):
        if m.id in siblings.functions and m.id not in excluded:
            add(m, 3.0, f"same method `{m.name}` of a class with a shared base", caller=True)
    me = Profile.of(ix, n, ctx.hub_min)
    qual = {sid: qual_of(sid) for sid in me.callees}
    for sid in siblings.related(ix, me) - excluded:
        m = siblings.functions[sid]
        for score, why, caller in pair_reasons(me, _profile(cache, ix, m, ctx.hub_min), qual):
            add(m, score, why, caller)
    for m, cos in siblings.embeddings(ctx, n, excluded):
        add(m, 2.0, f"code close to it (embedding cosine {cos:.2f})")
    return sorted(found.values(), key=lambda s: (-s.score, s.node.id))[:MAX_SIBLINGS]


# --- the check ---------------------------------------------------------------------------------------------------


CALLER_FAMILIES = frozenset({"async"})  # set by whoever calls the function, not chosen by its body


def usual_practices(sibs: list[Sibling], bodies: Bodies) -> tuple[dict[str, list[tuple[Sibling, Practice, int]]], int]:
    """(practice key -> the siblings that show it, with the line, for the practices enough siblings share; how many
    siblings' bodies were read). A sibling votes on a CALLER_FAMILIES practice only if it shares the function's caller:
    code that reads alike, or calls the same helpers, may still be called another way."""
    shown: dict[str, list[tuple[Sibling, Practice, int]]] = {}
    read = 0
    for s in sibs:
        fn = bodies.of(s.node)
        if fn is None or is_stub(fn):
            continue
        read += 1
        for key, (p, line) in practices(fn).items():
            if s.shares_caller or p.family not in CALLER_FAMILIES:
                shown.setdefault(key, []).append((s, p, line))
    need = max(MIN_SUPPORT, MAJORITY * read)
    return {k: v for k, v in shown.items() if len(v) >= need}, read


FAMILY_ORDER = ("errors", "context", "validation", "config", "logging", "async", "retries", "calls")
_CITE_PER_PRACTICE = 2


def _evidence(ctx: Context, sites: list[tuple[Sibling, Practice, int]]) -> list[Evidence]:
    """The cited sibling sites of one practice (path, line, what the sibling does there, why it is a sibling)."""
    return [
        Evidence(
            s.node.file_path,
            line,
            f"`{qual_of(s.node.id)}` does: {q.text}",
            ctx.head.line(s.node.file_path, line).strip()[:160],
            "RIGHT",
            "sibling: " + "; ".join(s.why[:2]),
        )
        for s, q, line in sites[:_CITE_PER_PRACTICE]
    ]


def _drift_line(sites: list[tuple[Sibling, Practice, int]], own: dict, n_sibs: int) -> str:
    """One line of the message: the practice, how many siblings show it, and what this function does there instead."""
    p = sites[0][1]
    mine = [q.text for q, _ in own.values() if q.family == p.family]
    instead = f" (this one does: {', '.join(mine[:2])})" if mine else ""
    return f"- {FAMILY_TEXT[p.family]}: {len(sites)} of {n_sibs} {p.text}{instead}"


def _facts(drifts: list[tuple[str, list]], n_sibs: int) -> dict:
    """The finding's facts: siblings read, the weakest support, and each practice with its family and support."""
    return {
        "siblings": n_sibs,
        "support": min(len(v) for _, v in drifts),
        "practices": [{"practice": k, "family": v[0][1].family, "support": len(v)} for k, v in drifts],
    }


def _finding(ctx: Context, n: Node, drifts: list[tuple[str, list]], n_sibs: int, own: dict, dropped: bool) -> Finding:
    """The design note of one function: each practice most siblings share that it departs from, with cited sites."""
    lines = [_drift_line(sites, own, n_sibs) for _, sites in drifts]
    evidence = [e for _, sites in drifts for e in _evidence(ctx, sites)]
    what = "; ".join(sites[0][1].text for _, sites in drifts)
    verb = "no longer does" if dropped else "does not do"
    facts = _facts(drifts, n_sibs)
    return Finding(
        rule="design-drift",
        severity="info",
        confidence=round(0.4 + 0.4 * facts["support"] / n_sibs, 2),
        title=f"`{qual_of(n.id)}` {verb} what most of its {n_sibs} siblings do: {what}",
        message=(
            f"Functions in this repository that do the same kind of job share a practice this change "
            f"{'removed' if dropped else 'leaves out'}:\n"
            + "\n".join(lines)
            + "\nFollow the repository's usual way, or say why this one differs."
        ),
        path=n.file_path,
        line=ctx.anchor_head(n),
        side="RIGHT",
        symbol=n.id,
        evidence=evidence,
        facts=facts,
        tags=["design"] + [f"design:{x['family']}" for x in facts["practices"]],
    )


def applies(key: str, own_methods: set[str]) -> bool:
    """A ``self.x(...)`` call practice (key ``call:.x``) applies only where the class defines or inherits x."""
    if not key.startswith("call:."):
        return True
    return key[len("call:.") :].split(".", 1)[0].split("(", 1)[0] in own_methods


def class_methods(ix: Index, n: Node) -> set[str]:
    """The method names n's class defines or inherits within the repository (empty for a module-level function)."""
    cid = class_id_of(n)
    if cid is None:
        return set()
    return {name for c in [cid, *ix.ancestors(cid)] for name in ix.methods_of(c)}


def inherited(ix: Index, n: Node, fn: ast.FunctionDef | ast.AsyncFunctionDef, bodies: Bodies) -> dict[str, tuple[Practice, int]]:
    """The practices of the ancestor method n delegates to with ``super().<name>(...)``: n has them too."""
    cid = class_id_of(n)
    if cid is None or f"call:super().{n.name}" not in practices(fn):
        return {}
    for anc in ix.ancestors(cid):
        m = ix.methods_of(anc).get(n.name)
        body = bodies.of(m) if m is not None else None
        if body is not None:
            return practices(body)
    return {}


def pick_drifts(usual: dict, own: dict, old: dict | None, own_methods: set[str]) -> list[tuple[str, list]]:
    """The practices to note: the best-supported one per family, families in FAMILY_ORDER, at most MAX_NOTES_PER_SYMBOL.

    A practice the function follows is no drift; for a modified function, neither is one it never followed; nor is a
    call of ``self.x(...)`` when the function's class has no method x (the siblings' class has its own step)."""
    best: dict[str, tuple[str, list]] = {}
    for key, sites in sorted(usual.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if key in own or (old is not None and key not in old) or not applies(key, own_methods):
            continue
        best.setdefault(sites[0][1].family, (key, sites))
    return [best[f] for f in FAMILY_ORDER if f in best][:MAX_NOTES_PER_SYMBOL]


def moved_whole(ctx: Context, bodies: tuple[Bodies, Bodies]) -> set[str]:
    """Added functions that are a removed function moved whole: the same name and the same code by the parser (layout
    and comments aside), now in another class or module.

    The engine pairs a move only when the qualified name stays (``ctx.moved``); a method moved into a new class, as when
    a class is split, would otherwise count as new code. ``bodies`` is (head, base)."""
    gone: dict[str, set[str]] = {}
    for sid in ctx.removed_ids - set(ctx.moved) - set(ctx.renamed):
        b = ctx.bix.symbols.get(sid)
        f = bodies[1].of(b) if b is not None and b.kind in _FUNCS else None
        if f is not None:
            gone.setdefault(f.name, set()).add(ast.dump(f))
    out = set()
    for sid in ctx.added_ids:
        n = ctx.hix.symbols.get(sid)
        f = bodies[0].of(n) if n is not None and n.name in gone else None
        if f is not None and ast.dump(f) in gone[f.name]:
            out.add(sid)
    return out


def _targets(ctx: Context, bodies: tuple[Bodies, Bodies] | None = None) -> list[tuple[Node, Node | None]]:
    """(head node, base node or None) of every added or modified Python function outside tests, moves aside."""
    bodies = bodies or (Bodies(ctx.head), Bodies(ctx.base))
    moved = set(ctx.moved.values()) | set(ctx.renamed.values()) | moved_whole(ctx, bodies)
    ids = sorted(ctx.modified_ids | (ctx.added_ids - moved))
    out = []
    for sid in ids:
        n = ctx.hix.symbols.get(sid)
        if n is not None and n.kind in _FUNCS and is_python(n) and not is_test_path(n.file_path):
            out.append((n, ctx.bix.symbols.get(sid) if sid in ctx.modified_ids else None))
    return out


def drift_note(
    ctx: Context, n: Node, before: Node | None, bodies: tuple[Bodies, Bodies], changed: set[str], profiles: dict[str, Profile]
) -> Finding | None:
    """The design note of one changed function, or None when it follows its siblings (or has too few)."""
    fn = bodies[0].of(n)
    sibs = find_siblings(ctx, n, changed, profiles)
    if fn is None or len(sibs) < MIN_SUPPORT:
        return None
    usual, read = usual_practices(sibs, bodies[0])
    if read < MIN_SUPPORT:
        return None
    own = {**inherited(ctx.hix, n, fn, bodies[0]), **practices(fn)}
    old = practices(f) if before is not None and (f := bodies[1].of(before)) is not None else None
    drifts = pick_drifts(usual, own, old, class_methods(ctx.hix, n))
    return _finding(ctx, n, drifts, read, own, dropped=old is not None) if drifts else None


def check_design_drift(ctx: Context) -> list[Finding]:
    """Design notes where an added or modified function departs from the practice its siblings share."""
    bodies = (Bodies(ctx.head), Bodies(ctx.base))
    targets = _targets(ctx, bodies)
    changed = {n.id for n, _ in targets}
    profiles: dict[str, Profile] = {}
    out: list[Finding] = []
    for n, before in targets:
        note = drift_note(ctx, n, before, bodies, changed, profiles)
        if note is not None:
            out.append(note)
    return out


def practice_counts(ctx: Context, n: Node) -> Counter:
    """For a reviewer or a test: how many of n's siblings show each practice (all of them, not only the usual ones)."""
    bodies = Bodies(ctx.head)
    c: Counter = Counter()
    for s in find_siblings(ctx, n, set()):
        fn = bodies.of(s.node)
        if fn is not None and not is_stub(fn):
            c.update(practices(fn).keys())
    return c
