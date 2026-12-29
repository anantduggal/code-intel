"""Lexical scans of C and C++ source: what can be read from the text where the grammar's tree is wrong or blind.

Tree-sitter does not preprocess. A macro it cannot expand can end a namespace early, run a function body past its own
closing brace, or wrap a whole header in an ERROR node. Each scan here counts tokens outside comments, string and
character literals and preprocessor lines, and gives the emitter one fact back: the namespaces around an offset, where
an overrun body really ends, a header's include guard, or whether an `#if` tests for C++.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from itertools import islice, pairwise

# code a scan or a rewrite must not touch: comments, string and character literals, preprocessor lines
SKIP = rb"//[^\n]*|/\*.*?\*/|R\"(?P<d>[^(\s]{0,16})\(.*?\)(?P=d)\"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|^[ \t]*#(?:\\\n|[^\n])*"

_BRACES = re.compile(SKIP + rb"|[{}]", re.DOTALL | re.MULTILINE)
# the next line with code after an offset: its indentation, then its first character (comments and blank lines skipped)
_NEXT_CODE = re.compile(rb"(?:\s|//[^\n]*|/\*.*?\*/)*?\n([ \t]*)(\S)", re.DOTALL)
_NS_TOKENS = re.compile(
    rb"//[^\n]*"  # line comment
    rb"|/\*.*?\*/"  # block comment
    rb'|R"([^(\s"\\]{0,16})\(.*?\)\1"'  # raw string
    rb'|"(?:[^"\\\n]|\\.)*"'  # string
    rb"|(?<![\w'])'(?:[^'\\\n]|\\.){1,8}'"  # character (a digit separator `1'000` follows a word character)
    rb"|^[ \t]*\#(?:[^\n\\]|\\.)*"  # preprocessor line, continuations included
    rb"|\b(?:inline\s+)?namespace\b(?:\s+([\w:]+))?\s*\{"  # namespace opening
    rb"|[{}]",
    re.MULTILINE | re.DOTALL,
)
_DIRECTIVE_WORD = re.compile(rb"#\s*(\w*)")
_ELSE_WORDS = frozenset({b"elif", b"else", b"elifdef", b"elifndef"})
_PP_LINE = re.compile(rb"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b(.*)")
_GUARD_TEXT = re.compile(rb"(?m)^[ \t]*#[ \t]*(\w+)[ \t]*([^\n]*)$")
_NOT_DEFINED = re.compile(rb"!\s*defined\s*\(?\s*(\w+)\s*\)?")

_CPLUSPLUS_ON = frozenset({"defined(__cplusplus)", "__cplusplus", "defined__cplusplus", "!(!defined(__cplusplus))"})
_CPLUSPLUS_OFF = frozenset(
    {"!defined(__cplusplus)", "!(defined(__cplusplus))", "!__cplusplus", "!(__cplusplus)", "!(defined__cplusplus)", "!defined__cplusplus"}
)

Namespaces = list[tuple[int, int, tuple[str, ...]]]  # (open brace, close brace, segments) of each named namespace


def blank(code: bytes) -> bytes:
    """``code`` with every byte but newlines made a space: gone for the grammar, with every offset and line kept."""
    return re.sub(rb"[^\n]", b" ", code)


def text_namespaces(src: bytes) -> Namespaces:
    """Every named namespace, by brace matching outside comments, literals and preprocessor lines, following the first
    branch of each `#if` (an `#else` repeating a `{` would unbalance it).

    Tree-sitter's error recovery can end a namespace early when a macro hides syntax (fmt's `FMT_TRY {} FMT_CATCH(...)
    {}` inside a function): the definitions after it are still found, and this scan gives them their namespace back."""
    if b"namespace" not in src:
        return []
    out: Namespaces = []
    stack: list[tuple[int, tuple[str, ...] | None]] = []  # every open brace; a namespace's carries its segments
    for m in _code_tokens(src):
        tok = m.group(0)
        if tok == b"{":
            stack.append((m.start(), None))
        elif tok != b"}":
            stack.append((m.end() - 1, _segments(tok, m.group(2))))
        elif stack and (opened := stack.pop())[1] is not None:
            out.append((opened[0], m.start(), opened[1]))
    out.extend((start, len(src), names) for start, names in stack if names is not None)
    return out


def _code_tokens(src: bytes) -> Iterator[re.Match[bytes]]:
    """The braces and namespace openings in code, in the first branch of each `#if`."""
    skipping: list[bool] = []  # per open #if: whether its current branch is skipped
    for m in _NS_TOKENS.finditer(src):
        tok = m.group(0)
        if tok[:1] in (b"/", b'"', b"R", b"'"):  # a comment, a string or a character
            continue
        stripped = tok.lstrip()
        if stripped.startswith(b"#"):
            _follow_first_branch(skipping, stripped)
        elif not (skipping and skipping[-1]):
            yield m


def _follow_first_branch(skipping: list[bool], directive: bytes) -> None:
    found = _DIRECTIVE_WORD.match(directive)
    word = found.group(1) if found is not None else b""
    if word.startswith(b"if"):
        skipping.append(any(skipping))
    elif word in _ELSE_WORDS and skipping:
        skipping[-1] = True
    elif word == b"endif" and skipping:
        skipping.pop()


def _segments(opening: bytes, name: bytes | None) -> tuple[str, ...]:
    """`namespace a::b {` -> (a, b); an inline or anonymous namespace adds no segment."""
    if opening.lstrip().startswith(b"inline") or not name:
        return ()
    return tuple(x.decode() for x in name.split(b"::") if x)


def namespace_at(spans: Namespaces, offset: int) -> tuple[str, ...]:
    """The segments of the namespaces around ``offset``, outermost first."""
    inside = sorted((s, names) for s, e, names in spans if s < offset < e)
    return tuple(seg for _s, names in inside for seg in names)


def better_namespace(tree_ns: tuple[str, ...], text_ns: tuple[str, ...]) -> tuple[str, ...]:
    """The textual namespace when it extends the tree's (recovery dropped one); else the tree's, less a namespace it
    nested inside its namesake where the text shows the two one after the other (recovery missed the first's `}`:
    fmt's `fmt::detail::detail`, gtest's `testing::testing`)."""
    if len(text_ns) > len(tree_ns) and text_ns[: len(tree_ns)] == tree_ns:
        return text_ns
    out = [tree_ns[0]] if tree_ns else []
    for seg in tree_ns[1:]:
        if seg != out[-1] or (seg, seg) in pairwise(text_ns):
            out.append(seg)
    return tuple(out)


def overrun_end(src: bytes, body_start: int, body_end: int) -> int | None:
    """Where a function body the grammar read as ``body_start..body_end`` really ends, when it ran past its own closing
    brace: the brace that closes it by lexical count comes at least two lines earlier, and the next code after that
    brace starts a line at column 0, as a top-level item does. None when the body did not overrun, or when the count
    cannot be trusted (braces in both branches of an `#if`; indented code after the brace, still inside a body)."""
    end = _lexical_close(src, body_start)
    if end is None or end >= body_end or src.count(b"\n", end, body_end) < 2:
        return None
    nxt = _NEXT_CODE.search(src, end, body_end)
    return end if nxt is not None and not nxt.group(1) else None


def _lexical_close(src: bytes, start: int) -> int | None:
    """The offset just past the `}` that closes the `{` at ``start``; None when the count never closes."""
    depth = 0
    for m in _BRACES.finditer(src, start):
        depth += {b"{": 1, b"}": -1}.get(m.group(0), 0)
        if depth == 0 and m.group(0) == b"}":
            return m.end()
    return None


def guard_macro(condition: bytes) -> bytes | None:
    """X for an include guard's test, `!defined(X)` or `!defined X`; None for any other condition."""
    found = _NOT_DEFINED.fullmatch(condition)
    return found.group(1) if found is not None else None


def text_guard(src: bytes) -> tuple[str, int]:
    """The include guard read from the text: the file's first two directives are `#ifndef X` (or `#if !defined(X)`)
    and a bare `#define X`. The grammar finds it in the tree, unless error recovery wraps the file in an ERROR node.
    Returns (macro, 0-based line of its #define), or ("", -1)."""
    directives = list(islice(_GUARD_TEXT.finditer(src), 2))
    if len(directives) < 2 or directives[1].group(1) != b"define":
        return "", -1
    test, define = directives
    word, cond = test.group(1), _code_part(test.group(2))
    name = cond if word == b"ifndef" else guard_macro(cond) if word == b"if" else None
    if not name or _code_part(define.group(2)).split() != [name]:
        return "", -1
    return name.decode(errors="replace"), src.count(b"\n", 0, define.start())


def _code_part(directive_rest: bytes) -> bytes:
    """A directive's text before any comment."""
    return directive_rest.split(b"//")[0].split(b"/*")[0].strip()


def cplusplus_test(cond: str) -> bool | None:
    """True when a condition says "read as C++", False when it says "read as C", None for anything else."""
    c = re.sub(r"\s+", "", cond)
    return True if c in _CPLUSPLUS_ON else False if c in _CPLUSPLUS_OFF else None


def outside_cplusplus(source: bytes) -> bytes:
    """The lines a C compiler reads: a C header's `#ifdef __cplusplus` branch (`extern "C" {`, `<cstring>`) is
    written for C++ includers and says nothing about the header's own language."""
    branches = _CplusplusBranches()
    return b"".join(line for line in source.splitlines(keepends=True) if branches.keeps(line))


class _CplusplusBranches:
    """Line by line: the `#if` depth, and the depth of the `#if` whose branch is C++-only while inside one."""

    def __init__(self) -> None:
        self.depth = 0
        self.skip_at: int | None = None

    def keeps(self, line: bytes) -> bool:
        """Whether a C compiler reads ``line`` (the directive that opens a C++ branch included)."""
        m = _PP_LINE.match(line)
        if m is not None and self._opens_cplusplus(m.group(1), m.group(2)):
            return False
        return self.skip_at is None

    def _opens_cplusplus(self, word: bytes, rest: bytes) -> bool:
        if word.startswith(b"if"):
            self.depth += 1
            if self.skip_at is None and b"__cplusplus" in rest and word != b"ifndef" and b"!" not in rest:
                self.skip_at = self.depth
                return True
        elif word == b"endif":
            if self.skip_at == self.depth:
                self.skip_at = None
            self.depth -= 1
        elif self.skip_at == self.depth:  # #else / #elif of the C++ branch: back to C
            self.skip_at = None
        return False


_CONDITIONS = re.compile(rb"(?m)^[ \t]*#[ \t]*(?:(if|ifdef|ifndef|elif|elifdef|elifndef|else|endif)\b|undef[ \t]+(\w+))")


def taken_back(src: bytes) -> Callable[[str, int], int | None]:
    """Asks for the line, from 1, on which a macro defined at a byte of the file is taken back with ``#undef``, None where it stays. An
    ``#undef`` under a condition that the definition does not stand under may not run, so it takes nothing back."""
    branches: list[tuple[int, int]] = []  # the open conditions: where each begins, and which branch of it this is
    at: list[int] = [0]
    around: list[tuple[tuple[int, int], ...]] = [()]  # the conditions from each byte of ``at`` on
    # name -> of each ``#undef`` of it the byte, the line, and the conditions around it
    undone: dict[bytes, list[tuple[int, int, tuple[tuple[int, int], ...]]]] = {}
    line, counted = 1, 0  # the lines are counted once, from one ``#undef`` to the next
    for found in _CONDITIONS.finditer(src):
        word, name = found.group(1), found.group(2)
        if name is not None:
            line, counted = line + src.count(b"\n", counted, found.start()), found.start()
            undone.setdefault(name, []).append((counted, line, tuple(branches)))
            continue
        if word.startswith(b"if"):
            branches.append((found.start(), 0))
        elif branches and word == b"endif":
            branches.pop()
        elif branches:
            branches[-1] = (branches[-1][0], branches[-1][1] + 1)
        at.append(found.start())
        around.append(tuple(branches))

    def line_of(name: str, defined: int) -> int | None:
        here = around[bisect_right(at, defined) - 1]
        found = undone.get(name.encode(), [])
        later = range(bisect_right(found, defined, key=lambda one: one[0]), len(found))
        return next((found[i][1] for i in later if here[: len(found[i][2])] == found[i][2]), None)

    return line_of
