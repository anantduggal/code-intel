"""Route paths in one canonical form across frameworks: a leading ``/`` and ``{name}`` for every parameter.

``/orders/<int:pk>/`` (Flask, Django), ``^orders/(?P<pk>[0-9]+)/$`` (Django ``re_path``), ``/orders/:id``
(Express, gin, echo), ``/orders/[id]`` (Next.js) and ``/orders/{id}`` (FastAPI, Spring, net/http) all become
``/orders/{pk}``-style paths, so a frontend call can be matched to a route whatever framework serves it. The raw
form is kept in the Endpoint's ``raw_path`` metadata.
"""

from __future__ import annotations

import re

_ANGLE = re.compile(r"<(?:[^:<>]+:)?([^<>]+)>")  # <int:pk> / <pk>
_COLON = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)\??")  # :id / :id?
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


def canonical(path: str, style: str = "brace") -> str:
    """Canonical form of a declared route (see module doc). *style*: brace | angle | colon | bracket | regex."""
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
        p = _COLON.sub(lambda m: "{" + m.group(1) + "}", p)
    elif style == "bracket":
        p = _BRACKET.sub(lambda m: "{" + m.group(1).lstrip(".") + "}", p)
    p = _BRACE.sub(lambda m: "{" + m.group(1) + "}", p)
    if not p.startswith("/"):
        p = "/" + p
    return _SLASHES.sub("/", p)


def match_key(path: str) -> str:
    """Parameter names dropped and trailing slash ignored: what two sides must agree on to match."""
    p = canonical(path)
    p = re.sub(r"\{[^}]*\}", "{}", p)
    return p.rstrip("/") or "/"
