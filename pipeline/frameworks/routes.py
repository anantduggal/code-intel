"""Route paths in one canonical form across frameworks: a leading ``/`` and ``{name}`` for every parameter.

``/orders/<int:pk>/`` (Flask, Django), ``^orders/(?P<pk>[0-9]+)/$`` (Django ``re_path``), ``/orders/:id``
(Express, gin, echo), ``/orders/[id]`` (Next.js) and ``/orders/{id}`` (FastAPI, Spring, net/http) all become
``/orders/{pk}``-style paths, so a frontend call can be matched to a route whatever framework serves it. The raw
form is kept in the Endpoint's ``raw_path`` metadata. A regex route is read by Python's regex parser and can serve
several shapes (an optional group, an alternation); :func:`regex_forms` lists them.
"""

from __future__ import annotations

import importlib
import logging
import re
from typing import Any

from pipeline.frameworks.route_match import ANY

logger = logging.getLogger(__name__)

_ANGLE = re.compile(r"<(?:[^:<>]+:)?([^<>]+)>")  # <int:pk> / <pk>
# :id / :id? / :id(\\d+) (Express) / :id{[0-9]+} (Hono): the name stays, a pattern after it goes
_COLON = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)(?:\([^)]*\)|\{[^}]*\})?\??")
_OPTIONAL_SEGMENT = re.compile(r"\{(/[^{}]*)\}")  # Express 5 "/orders{/:id}": the segment, braces dropped
_SPLAT = re.compile(r"(?<![A-Za-z0-9_}])\*([A-Za-z_][A-Za-z0-9_]*)?")  # Express "*" / "*rest" (5), Hono "*"
_BRACKET = re.compile(r"\[\[?\.{0,3}([^\]]+)\]?\]")  # [id] / [...slug] / [[...slug]]
_BRACE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")  # {id} / {id:path} / {id:[0-9]+}
_NAMED_GROUP = re.compile(r"\(\?P<([A-Za-z_][A-Za-z0-9_]*)>[^)]*\)")
_GROUP = re.compile(r"\((?!\?)[^)]*\)")
_SLASHES = re.compile(r"/{2,}")


def join(*parts: str) -> str:
    """Join route parts with single slashes; keep the last part's trailing slash; always a leading ``/``."""
    pieces = [p for p in parts if p]
    if not pieces:
        return "/"
    joined = "/".join(p.strip("/") for p in pieces if p.strip("/"))
    trailing = pieces[-1].endswith("/")
    out = "/" + joined
    if trailing and not out.endswith("/"):
        out += "/"
    return _SLASHES.sub("/", out)


def known_end(path: str) -> tuple[str, bool]:
    """What is known of a path that holds ANY where a part of it is computed when the code runs, and whether its front is open: all that stands
    behind the last such part. ``/api/${version}/orders`` is served at a path that ends with ``/orders``; which one, nobody can say."""
    _before, computed, rest = path.rpartition(ANY)
    if not computed:
        return path, False
    _same_segment, slash, end = rest.partition("/")
    return slash + end, True


def is_unread(path: str) -> bool:
    """Whether nothing is known of what a path ends with."""
    end, is_open = known_end(path)
    return is_open and not end.strip("/")


def canonical(path: str, style: str = "brace") -> str:
    """Canonical form of a declared route (see module doc). *style*: brace | angle | colon | bracket | regex.

    A regex route can serve several URL shapes (see :func:`regex_forms`); this is the first, the fullest one.
    """
    if style == "regex":
        forms = regex_forms(path)
        if forms:
            return finish(forms[0])
    return finish(fragment(path, style))


def fragment(path: str, style: str = "brace") -> str:
    """One piece of a route in canonical parameter syntax, without the leading ``/`` that :func:`finish` adds.

    Django composes an include prefix and a route by plain string concatenation (``"inc"`` + ``"<pk>/"`` serves
    ``/inc<pk>/``), so pieces are converted one at a time and then concatenated, never joined with a ``/``.
    For ``regex`` this is the textual rewrite used only when :func:`regex_forms` cannot read the pattern.
    """
    p = path.strip()
    if style == "regex":
        p = p.lstrip("^").rstrip("$")
        if p.endswith("\\Z"):
            p = p[:-2]
        p = _NAMED_GROUP.sub(lambda m: "{" + m.group(1) + "}", p)
        p = _GROUP.sub("{param}", p)
        p = p.replace("\\.", ".").replace("\\-", "-").replace("\\/", "/")
        p = p.replace("?", "")
    elif style == "angle":
        p = _ANGLE.sub(lambda m: "{" + m.group(1) + "}", p)
    elif style == "colon":
        p = _OPTIONAL_SEGMENT.sub(lambda m: m.group(1), p)
        p = _COLON.sub(lambda m: "{" + m.group(1) + "}", p)
        p = _SPLAT.sub(lambda m: "{" + (m.group(1) or "param") + "}", p)
    elif style == "bracket":
        p = _BRACKET.sub(lambda m: "{" + m.group(1).lstrip(".") + "}", p)
    return _BRACE.sub(lambda m: "{" + m.group(1) + "}", p)


_OPTIONAL_PARAM = re.compile(r"/:[A-Za-z_][A-Za-z0-9_]*(?:\([^)]*\)|\{[^}]*\})?\?")  # Express 4 / Koa "/:id?"
_PARAM_BEFORE = re.compile(r":[A-Za-z_][A-Za-z0-9_]*$")


def colon_forms(path: str, limit: int = 4) -> list[str]:
    """The URL shapes an Express-style path serves, fullest first, at most *limit*.

    An optional part is present in the first form and absent in the next: Express 5 ``/user/:id{/:op}`` serves
    ``/user/:id/:op`` and ``/user/:id``; Express 4 / Koa ``/search/:query?`` serves ``/search/:query`` and
    ``/search``. A brace right after a parameter with no parameter of its own and no leading ``/`` is Hono's
    pattern for that parameter (``:id{[0-9]+}``), not an optional part.
    """
    out: list[str] = []
    stack = [path]
    while stack and len(out) < limit:
        p = stack.pop(0)
        span = _optional_group(p)
        if span is not None:
            start, end = span
            stack[:0] = [p[:start] + p[start + 1 : end - 1] + p[end:], p[:start] + p[end:]]
            continue
        m = _OPTIONAL_PARAM.search(p)
        if m is not None:
            stack[:0] = [p[: m.end() - 1] + p[m.end() :], p[: m.start()] + p[m.end() :]]
            continue
        if p not in out:
            out.append(p)
    return out or [path]


def _optional_group(p: str) -> tuple[int, int] | None:
    """(start, end) of the first ``{...}`` optional group, nesting respected; None if there is none."""
    i = 0
    while i < len(p):
        if p[i] == "{":
            depth, j = 0, i
            while j < len(p):
                depth += {"{": 1, "}": -1}.get(p[j], 0)
                j += 1
                if depth == 0:
                    break
            if depth != 0:
                return None
            inner = p[i + 1 : j - 1]
            # after ":id", "{[0-9]+}" / "{.+\\.png}" is Hono's pattern for it; "{/:op}" / "{.:format}" is optional
            if not _PARAM_BEFORE.search(p[:i]) or ":" in inner or inner.startswith("/"):
                return (i, j)
            i = j
            continue
        i += 1
    return None


def finish(p: str) -> str:
    """A leading ``/`` and no doubled slashes."""
    if not p.startswith("/"):
        p = "/" + p
    return _SLASHES.sub("/", p)


# -- regex routes ----------------------------------------------------------------------------------------------
#
# Python's own regex parser reads the pattern, so escapes, character classes and nested groups come out the way the
# resolver that serves them reads them. The textual rewrite it replaces left regex syntax in 126 of the 914 paths
# found in Django 5.1.4 (its reverse() tests): "(?:foo|bar)(\w+)/" became "/(:foo|bar){param}/". The parser is
# private (re._parser, Python 3.11+); any failure falls back to fragment(), and the Django plug-in marks the route.
def _private_re(name: str) -> Any:
    """``re._parser`` / ``re._constants`` (private, so not in the type stubs); None on a Python without them."""
    try:
        return importlib.import_module(f"re.{name}")
    except ImportError:  # pragma: no cover - a Python without the private parser
        return None


_rp: Any = _private_re("_parser")
_rc: Any = _private_re("_constants")

WILDCARD = "{param}"  # a value the route matches but does not name (an unnamed group, \d+, .*, [a-z])
FORMS_LIMIT = 4
_W = "\x01"  # a varying run inside a form under construction
_DOT = "\x02"  # an unescaped "."; one alone is almost always a sloppy literal dot ("^robots.txt$")
_MAX_LITERAL = 256  # a literal repeat longer than this ("a{1000000}") is a wildcard, not a string


def regex_forms(pattern: str, limit: int = FORMS_LIMIT) -> list[str] | None:
    """The URL shapes a route regex serves, as canonical fragments, fullest first; ``None`` if unreadable.

    Named groups become ``{name}``, other varying parts ``{param}``; anchors and lookarounds go. An optional
    group gives its one-occurrence form first and then the form without it, and an alternation gives one form
    per branch, so ``^items/(?:(?P<page>\\d+)/)?$`` serves ``items/{page}/`` and ``items/``. At most *limit*.
    """
    if _rp is None:
        return None
    try:
        tree = _rp.parse(pattern)
        names = {num: name for name, num in tree.state.groupdict.items()}
        raw = _RegexWalk(names, limit).seq(list(tree))
    except Exception:  # noqa: BLE001 - re.error for a bad pattern, or a regex parser that changed shape: no forms
        logger.debug("route regex %r not expanded", pattern, exc_info=True)
        return None
    out: list[str] = []
    for form in raw:
        text = re.sub(_W + "+", WILDCARD, form).replace(_DOT, ".")
        if text not in out:
            out.append(text)
    return out[:limit] or None


class _RegexWalk:
    def __init__(self, names: dict[int, str], limit: int) -> None:
        self.names = names
        self.limit = limit
        c = _rc
        self._repeats = {c.MAX_REPEAT, c.MIN_REPEAT, getattr(c, "POSSESSIVE_REPEAT", c.MAX_REPEAT)}
        self._silent = {c.AT, c.ASSERT, c.ASSERT_NOT}

    def seq(self, items: list) -> list[str]:
        forms = [""]
        for op, av in items:
            alts = self.item(op, av)
            forms = _dedup(a + b for a in forms for b in alts)[: self.limit]
        return forms

    def item(self, op, av) -> list[str]:
        c = _rc
        if op is c.LITERAL:
            return [chr(av)]
        if op is c.ANY:
            return [_DOT]
        if op is c.IN:  # [$] is an escaped literal; any real class is one varying character
            return [chr(av[0][1])] if len(av) == 1 and av[0][0] is c.LITERAL else [_W]
        if op is c.SUBPATTERN:
            group, _add, _del, body = av
            if group is None:
                return self.seq(list(body))
            return ["{" + self.names.get(group, "param") + "}"]
        if op is getattr(c, "ATOMIC_GROUP", None):
            return self.seq(list(av))
        if op is c.BRANCH:
            return _dedup(f for branch in av[1] for f in self.seq(list(branch)))[: self.limit]
        if op in self._repeats:
            return self.repeat(av[0], av[1], list(av[2]))
        if op in self._silent:
            return [""]
        if op is c.GROUPREF:  # (?P=name): the same value again
            return ["{" + self.names.get(av, "param") + "}"]
        return [_W]  # NOT_LITERAL ([^/]), CATEGORY, conditional groups, ...

    def repeat(self, lo: int, hi, body: list) -> list[str]:
        forms = self.seq(body)
        if all(f in (_W, _DOT) for f in forms):  # \d+, .*, [^/]+: one varying run
            return [_W, ""] if lo == 0 else [_W]
        n = max(lo, 1)
        full = [f * n if len(f) * n <= _MAX_LITERAL else _W for f in forms]
        return _dedup([*full, ""]) if lo == 0 else _dedup(full)


def _dedup(forms) -> list[str]:
    out: list[str] = []
    for f in forms:
        if f not in out:
            out.append(f)
    return out


def match_key(path: str) -> str:
    """Parameter names dropped and trailing slash ignored: what two sides must agree on to match."""
    p = canonical(path)
    p = re.sub(r"\{[^}]*\}", "{}", p)
    return p.rstrip("/") or "/"
