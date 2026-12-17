"""Which of a C++ name's overloads a call reaches, without the compiler's types.

The overloads whose parameters take as many arguments come first. Of those, the one whose parameters match best
what is known of the arguments: a literal's type (`"x"` is a `char*`), a name's declared type (a parameter or local
of the caller), a cast's (`std::string(s)`), and the argument's own name, which callers often share with the
parameter (`vformat_to(buf, fmt, args, loc)`). A parameter typed by a template parameter of the overload matches
anything, so it adds nothing: the score only rewards, it never penalises. Ties keep source order, but a copy or move
constructor comes last, since `FilePath(name)` written out converts a name and does not copy a path.
"""

from __future__ import annotations

import re
from functools import lru_cache

from code_intel.models import Node

Hint = tuple[str | None, str | None]  # what is known of one argument: its type as written, and its name

_QUALIFIERS = re.compile(r"\b(?:const|volatile|struct|class|union|typename|mutable|static|constexpr)\b|[*&]")
_SMART = re.compile(r"^(?:std::)?(?:unique_ptr|shared_ptr|weak_ptr)\s*<(.+)>$")
_TEMPLATE_ARGS = re.compile(r"<[^<>]*>")
_PARAM = re.compile(r"^(?P<type>.*?[\w>*&\]\s])(?P<name>[A-Za-z_]\w*)\s*(?:\[[^\]]*\])?$", re.DOTALL)
_TEMPLATE_PARAM = re.compile(r"\b(?:typename|class)\s*(?:\.\.\.)?\s*([A-Za-z_]\w*)")
_TYPE_SCORE, _NAME_SCORE = 3, 1


@lru_cache(maxsize=1 << 16)  # the same written names and parameter lists recur across a repository's calls
def plain(text: str) -> str:
    """A written name or type without template arguments, qualifiers, `*` or `&`, a smart pointer as what it holds."""
    text = _QUALIFIERS.sub(" ", text).strip()
    smart = _SMART.match(text.replace(" ", ""))
    if smart:
        text = smart.group(1)
    while "<" in text and _TEMPLATE_ARGS.search(text):
        text = _TEMPLATE_ARGS.sub("", text)
    return "".join(text.split()).lstrip(":")


def choose(found: list[Node], args: list[Hint], rule: str) -> tuple[Node | None, str]:
    """The definition a call with ``args`` reaches among ``found`` (one name's), and the rule: ``rule`` for the only
    one, `overload` for one chosen among several."""
    if not found:
        return None, "not_a_repository_function"
    if len(found) == 1:
        return found[0], rule
    fit = [n for n in found if _arity(n.parameters)[0] <= len(args) <= _arity(n.parameters)[1]] or found
    return min(fit, key=lambda n: (-_score(n, args), _copies(n))), "overload"


def _score(n: Node, args: list[Hint]) -> int:
    """How well an overload's parameters match what is known of the arguments."""
    held = _held(n.source or "")
    score = 0
    for (arg_type, arg_name), (param_type, param_name) in zip(args, _params(n.parameters), strict=False):
        score += _NAME_SCORE if arg_name and arg_name == param_name else 0
        score += _TYPE_SCORE if arg_type and _same(arg_type, param_type, held) else 0
    return score


def _same(arg_type: str, param_type: str, held: frozenset[str]) -> bool:
    """Whether two written types name the same type, a pointer only matching a pointer; never a template parameter."""
    a, p = _shape(arg_type), _shape(param_type)
    return p[0] not in held and bool(p[0]) and a == p


def _shape(text: str) -> tuple[str, bool]:
    """A written type's last name segment, and whether it is a pointer."""
    return plain(text).rsplit("::", 1)[-1], "*" in text or text.rstrip().endswith("]")


@lru_cache(maxsize=1 << 14)
def _held(source: str) -> frozenset[str]:
    """The template parameters a definition's `template <..>` header declares."""
    return frozenset(_TEMPLATE_PARAM.findall(template_header(source)))


@lru_cache(maxsize=1 << 14)
def _split(parameters: str | None) -> tuple[str, ...]:
    """A parameter list's parameters as written, split at its top-level commas (defaults kept)."""
    inner = (parameters or "()").strip()[1:-1].strip()
    if inner in ("", "void"):
        return ()
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        depth += (ch in "(<[{") - (ch in ")>]}")
        if ch == "," and depth == 0:
            parts.append(inner[start:i])
            start = i + 1
    parts.append(inner[start:])
    return tuple(p.strip() for p in parts)


def _default(part: str) -> bool:
    """Whether a parameter has a default: an `=` outside its brackets that is not part of `==`, `<=`, `>=`, `!=`."""
    depth = 0
    for i, ch in enumerate(part):
        depth += (ch in "(<[{") - (ch in ")>]}")
        if ch == "=" and depth == 0 and part[i - 1 : i] not in ("=", "<", ">", "!") and part[i + 1 : i + 2] != "=":
            return True
    return False


@lru_cache(maxsize=1 << 14)
def _params(parameters: str | None) -> tuple[tuple[str, str], ...]:
    """Each parameter's (type as written, name); a parameter written without a name has an empty one."""
    out = []
    for part in _split(parameters):
        p = part.split("=", 1)[0].strip() if _default(part) else part
        m = _PARAM.match(p)
        out.append((m.group("type").strip(), m.group("name")) if m and m.group("type").strip() else (p, ""))
    return tuple(out)


@lru_cache(maxsize=1 << 14)
def _arity(parameters: str | None) -> tuple[int, int]:
    """How many arguments a parameter list takes: at least, at most (`(int a, int b = 2)` is 1, 2)."""
    parts = _split(parameters)
    variadic = bool(parts) and parts[-1].endswith("...")
    required = len(parts) - sum(map(_default, parts)) - variadic
    return max(required, 0), (1 << 30) if variadic else len(parts)


def _copies(n: Node) -> bool:
    """Whether a method is a copy or move constructor: its one parameter is its own class, by reference."""
    params = (n.parameters or "").strip()[1:-1]
    return bool(re.fullmatch(rf"\s*(?:const\s+)?{re.escape(n.name)}\s*&{{1,2}}\s*\w*\s*", params))


def template_header(source: str) -> str:
    """The `template <..>` header a definition's source starts with (brackets may nest), or ''."""
    start = source.find("template")
    if start < 0 or "<" not in source[start:]:
        return ""
    depth, begin = 0, source.index("<", start)
    for i in range(begin, len(source)):
        depth += {"<": 1, ">": -1}.get(source[i], 0)
        if depth == 0:
            return source[begin : i + 1]
    return ""
