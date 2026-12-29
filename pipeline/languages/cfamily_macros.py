"""Rewrite, in place and byte for byte, the macros that make tree-sitter misread C and C++ declarations.

The grammar sees macros unexpanded. Most are code and parse as calls, but a few families break the declaration they
sit in, and the definitions after it:

* An export macro between ``class`` and the name (``class LEVELDB_EXPORT DB {``, ``class GTEST_API_ X``) turns the
  class into a function named ``DB``: it becomes spaces.
* A namespace macro alone on its line (``FMT_BEGIN_NAMESPACE``, defined ``namespace fmt { inline namespace v12 {``)
  becomes ``namespace fmt{`` padded with spaces, and its END twin becomes ``}``, so definitions get their namespace.
* A macro defined empty (``FMT_BEGIN_EXPORT``) alone on its line becomes spaces instead of gluing to the next
  declaration.
* The ``extern "C" {`` that a C header opens for C++ includers inside ``#ifdef __cplusplus``, and the ``}`` that closes
  it, become spaces: the grammar cannot pair that brace and nests the rest of the header under the ``#ifdef``. The
  test itself is then decided by the file's language.
* A comment inside a directive continued over several lines (``x, /* save 'p' */ \\``) becomes spaces: the grammar
  ends the directive at such a comment and reads the rest of the body as code, which breaks the declarations after it.
* A function-like macro that expands to attributes only (thread-safety annotations: ``GUARDED_BY(mu_)``) becomes
  spaces, through its closing parenthesis.
* A specifier macro, one that expands to storage class or function specifiers and attributes only (``LUA_API`` is
  ``extern``, ``FMT_CONSTEXPR`` is ``constexpr``, ``LEVELDB_EXPORT`` is an attribute or nothing), becomes the
  specifiers it expands to, as many as fit in its name. Before a return type the grammar cannot tell it from a type:
  ``LUA_API lua_CFunction lua_atpanic (...)`` would be a function named ``lua_CFunction``.

Only macros the repository itself ``#define``s are touched, and a replacement never changes a byte offset or a line, so
every node's span is the span in the file as written.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from pipeline.languages.cfamily_text import SKIP, blank

Definitions = dict[bytes, set[bytes]]  # macro name -> every body the repository defines it with

_DEFINE = re.compile(rb"(?m)^[ \t]*#[ \t]*define[ \t]+(\w+)(?![\w(])((?:[^\n\\]|\\\n|\\.)*)")
_DEFINE_FN = re.compile(rb"(?m)^[ \t]*#[ \t]*define[ \t]+(\w+)\([^)\n]*\)((?:[^\n\\]|\\\n|\\.)*)")
_WORD = rb"\b(?P<macro>\w+)"
_CALL = re.compile(_WORD + rb"\s*\(")
_CODE_WORD = re.compile(SKIP + b"|" + _WORD, re.DOTALL | re.MULTILINE)
_CODE_CALL = re.compile(SKIP + b"|" + _CALL.pattern, re.DOTALL | re.MULTILINE)
_WORD_BYTES = re.sub(rb"\W", b" ", bytes(range(256)))  # split on exactly the non-word bytes of _CALL
_COMMENT = re.compile(rb"/\*.*?\*/|//.*")
_NS_OPEN = re.compile(rb"(?:(inline[ \t]+)?namespace[ \t]+(\w+)[ \t]*\{[ \t]*)+")
_NS_ONE = re.compile(rb"(inline[ \t]+)?namespace[ \t]+(\w+)")
_NS_CLOSE = re.compile(rb"(?:\}\s*)+")
_TWIN_WORDS = ((b"BEGIN", b"END"), (b"OPEN", b"CLOSE"), (b"START", b"END"))
_NO_SYNTAX = frozenset({b"", b"export {", b"}"})  # module export braces, or nothing
_ALL_CAPS = re.compile(rb"[A-Z][A-Z0-9_]*_[A-Z0-9_]*|[A-Z]{2,}[A-Z0-9]*")
_MACRO_LINE = re.compile(rb"(?m)^([ \t]*)([A-Z_][A-Za-z0-9_]*)(?=[ \t]*(?://[^\n]*|/\*[^\n]*)?\r?$)")
_CLASS_MACROS = re.compile(rb"\b(class|struct|union)([ \t]+)((?:[A-Z_][A-Z0-9_]*[ \t]+)+)(?=[A-Za-z_]\w*)")
# what a specifier macro may expand to: storage class and function specifiers, and attributes
_SPEC_WORDS = frozenset(
    b"extern static inline __inline __inline__ __forceinline constexpr consteval constinit thread_local "
    b"_Thread_local __thread _Noreturn".split()
)
_ATTRIBUTE = re.compile(rb"__attribute__\s*\(\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)\)|__declspec\s*\((?:[^()]|\([^()]*\))*\)|\[\[.*?\]\]")
_DROPPED_WORDS = frozenset({b"export"})  # a module export: allowed in a specifier macro, not written back
_KEYWORDS = _SPEC_WORDS | _DROPPED_WORDS | frozenset(b"const volatile register auto signed unsigned void".split())
# `#ifdef __cplusplus` / `extern "C" {` / `#endif`, and its closing `}`: a brace the grammar cannot pair, which nests the
# rest of the header under the `#ifdef`
_EXTERN_C_OPEN = re.compile(
    rb'(?m)(^[ \t]*#[ \t]*if[^\n]*__cplusplus[^\n]*\n)([ \t]*extern[ \t]*"C"[ \t]*\{[^\n]*)(?=\n[ \t]*#[ \t]*endif)'
)
_EXTERN_C_CLOSE = re.compile(rb"(?m)(^[ \t]*#[ \t]*if[^\n]*__cplusplus[^\n]*\n)([ \t]*\}[^\n]*)(?=\n[ \t]*#[ \t]*endif)")
_CONTINUED_DIRECTIVE = re.compile(rb"(?m)^[ \t]*#(?:[^\n\\]|\\.)*\\\r?\n(?:(?:[^\n\\]|\\.)*\\\r?\n)*(?:[^\n\\]|\\.)*")
_BLOCK_COMMENT = re.compile(rb"/\*.*?\*/", re.DOTALL)
_PAREN_LIMIT = 4096  # an annotation's arguments end within this many bytes, or it is left alone


def macro_rewriter(sources: Iterable[bytes]) -> Callable[[bytes], bytes]:
    """The rewrite for one repository, from the ``#define``s in all its C and C++ files: apply it to each file before
    parsing it."""
    defs, fn_defs = _definitions(sources)
    specifiers, annotations = _specifier_macros(defs, fn_defs)
    return _Rewriter(_line_macros(defs), _export_macros(defs), specifiers, annotations)


def object_macros(sources: Iterable[bytes]) -> Definitions:
    """Each object-like macro the sources define, with every body it is defined with (`LUA_API` -> `extern`,
    `__declspec(dllexport)`, ...)."""
    return _definitions(sources)[0]


def _definitions(sources: Iterable[bytes]) -> tuple[Definitions, Definitions]:
    """Object-like and function-like macros, each with its bodies, comments and line continuations removed."""
    defs: Definitions = {}
    fn_defs: Definitions = {}
    for src in sources:
        if b"#" not in src:
            continue
        for pattern, into in ((_DEFINE, defs), (_DEFINE_FN, fn_defs)):
            for m in pattern.finditer(src):
                body = b" ".join(m.group(2).replace(b"\\\n", b" ").split())
                into.setdefault(m.group(1), set()).add(_COMMENT.sub(b"", body).strip())
    return defs, fn_defs


# -- macros alone on their line ----------------------------------------------------------------------------------------


def _line_macros(defs: Definitions) -> dict[bytes, bytes]:
    """Macro -> what it becomes when alone on its line: spaces for one with no syntax of its own, the namespace it
    opens (or its closing brace) for a namespace macro and its twin."""
    out = {name: b" " * len(name) for name, bodies in defs.items() if bodies == {b""} or (len(bodies) > 1 and bodies <= _NO_SYNTAX)}
    out.update(_namespace_macros(defs))
    return out


def _namespace_macros(defs: Definitions) -> dict[bytes, bytes]:
    """A macro that opens namespaces, paired with the twin that closes as many (`FMT_BEGIN_NAMESPACE`, `.._END_..`)."""
    opens, closes = _namespace_bodies(defs)
    out: dict[bytes, bytes] = {}
    for name, (count, short) in opens.items():
        twin = next((name.replace(a, b) for a, b in _TWIN_WORDS if a in name and closes.get(name.replace(a, b)) == count), None)
        if twin is not None and len(short) <= len(name):
            out[name] = short.ljust(len(name))
            out[twin] = (b"}" if short else b"").ljust(len(twin))
    return out


def _namespace_bodies(defs: Definitions) -> tuple[dict[bytes, tuple[int, bytes]], dict[bytes, int]]:
    """Macros defined once as namespace openings -> (namespaces opened, the short opening of the named ones), and
    macros defined once as closing braces -> how many."""
    opens: dict[bytes, tuple[int, bytes]] = {}
    closes: dict[bytes, int] = {}
    for name, bodies in defs.items():
        body = next(iter(bodies)) if len(bodies) == 1 else None
        if body is not None and _NS_OPEN.fullmatch(body):
            names = [m.group(2) for m in _NS_ONE.finditer(body) if not m.group(1)]
            opens[name] = (len(_NS_ONE.findall(body)), b"namespace " + b"::".join(names) + b"{" if names else b"")
        elif body is not None and _NS_CLOSE.fullmatch(body):
            closes[name] = body.count(b"}")
    return opens, closes


def _export_macros(defs: Definitions) -> set[bytes]:
    """ALL-CAPS macros with no call in any body but an attribute: what may sit between `class` and a class's name."""
    return {
        name
        for name, bodies in defs.items()
        if _ALL_CAPS.fullmatch(name) and all(b"(" not in b or b.startswith((b"__attribute__", b"__declspec")) for b in bodies)
    }


# -- specifier and annotation macros ---------------------------------------------------------------------------------


def _specifier_macros(defs: Definitions, fn_defs: Definitions) -> tuple[dict[bytes, bytes], set[bytes]]:
    """Object-like macros every definition of which expands to specifiers and attributes only (through other such
    macros too), each mapped to the specifiers it expands to, cut and padded to the name's length; and the
    function-like macros that expand to attributes only."""
    words: dict[bytes, list[bytes]] = {}
    annotations: set[bytes] = set()
    while _add_annotations(fn_defs, annotations) | _add_specifiers(defs, words, annotations):
        pass  # each pass can make macros defined through the ones it found qualify
    return {name: _fit(ws, len(name)) for name, ws in words.items()}, annotations


def _add_annotations(fn_defs: Definitions, annotations: set[bytes]) -> bool:
    added = False
    for name, bodies in fn_defs.items():
        if name not in annotations and name not in _KEYWORDS and all(_attributes_only(b, annotations) for b in bodies):
            annotations.add(name)
            added = True
    return added


def _attributes_only(body: bytes, annotations: set[bytes]) -> bool:
    rest = _strip_calls(_ATTRIBUTE.sub(b" ", body), annotations)
    return rest is not None and not rest.split()


def _add_specifiers(defs: Definitions, words: dict[bytes, list[bytes]], annotations: set[bytes]) -> bool:
    added = False
    for name, bodies in defs.items():
        if name in words or name in _KEYWORDS:
            continue
        found = _specifier_words(sorted(bodies), words, annotations)
        if found is not None:
            words[name] = list(dict.fromkeys(found))
            added = True
    return added


def _specifier_words(bodies: list[bytes], words: dict[bytes, list[bytes]], annotations: set[bytes]) -> list[bytes] | None:
    """The specifiers the bodies expand to; None when one has anything else."""
    found: list[bytes] = []
    for body in bodies:
        rest = _strip_calls(_ATTRIBUTE.sub(b" ", body), annotations)
        if rest is None:
            return None
        for word in rest.split():
            expansion = [] if word in _DROPPED_WORDS else [word] if word in _SPEC_WORDS else words.get(word)
            if expansion is None:
                return None
            found.extend(expansion)
    return found


def _fit(words: list[bytes], width: int) -> bytes:
    """As many of ``words`` as fit in ``width`` bytes, padded to it."""
    while words and len(b" ".join(words)) > width:
        words = words[:-1]
    return b" ".join(words).ljust(width)


def _may_call(body: bytes, names: set[bytes]) -> bool:
    # A body of ordinary calls needs no Python loop over the matches.
    return bool(names) and b"(" in body and not names.isdisjoint(body.translate(_WORD_BYTES).split())


def _strip_calls(body: bytes, names: set[bytes]) -> bytes | None:
    """``body`` with every invocation of a macro in ``names`` taken out; None when one is not closed."""
    if not _may_call(body, names):
        return body
    # The set grows as annotations are found. Start over after each removal: A B(1) (2) can expose A (2).
    while True:
        for m in _CALL.finditer(body):
            if m[1] in names:
                break
        else:
            return body
        end = _close_paren(body, m.end() - 1)
        if end is None:
            return None
        body = body[: m.start()] + b" " + body[end:]


def _close_paren(src: bytes, i: int) -> int | None:
    """The offset just past the `)` that closes the `(` at ``i``; None when it is not closed within the limit."""
    depth = 0
    for j in range(i, min(len(src), i + _PAREN_LIMIT)):
        depth += {0x28: 1, 0x29: -1}.get(src[j], 0)
        if depth == 0 and src[j] == 0x29:
            return j + 1
    return None


# -- the rewrite ---------------------------------------------------------------------------------------------------


class _Rewriter:
    """The passes for one repository's macros, applied in order to each file."""

    def __init__(self, line_sub: dict[bytes, bytes], exports: set[bytes], specifiers: dict[bytes, bytes], annotations: set[bytes]) -> None:
        self.line_sub = line_sub
        self.exports = exports
        self.specifiers = specifiers
        self.annotations = annotations

    def __call__(self, src: bytes) -> bytes:
        passes = (
            self._extern_c,
            self._comments_in_continued_directives,
            self._line_macros,
            self._annotations,
            self._specifiers,
            self._class_exports,
        )
        for rewrite in passes:
            src = rewrite(src)
        return src

    @staticmethod
    def _extern_c(src: bytes) -> bytes:
        if b"__cplusplus" not in src:
            return src
        for idiom in (_EXTERN_C_OPEN, _EXTERN_C_CLOSE):
            src = idiom.sub(lambda m: m.group(1) + blank(m.group(2)), src)
        return src

    @staticmethod
    def _comments_in_continued_directives(src: bytes) -> bytes:
        if b"\\" not in src or b"/*" not in src:
            return src
        return _CONTINUED_DIRECTIVE.sub(lambda m: _BLOCK_COMMENT.sub(lambda c: blank(c.group(0)), m.group(0)), src)

    def _line_macros(self, src: bytes) -> bytes:
        if not self.line_sub:
            return src
        return _MACRO_LINE.sub(lambda m: m.group(1) + self.line_sub[m.group(2)] if m.group(2) in self.line_sub else m.group(0), src)

    def _annotations(self, src: bytes) -> bytes:
        if not _may_call(src, self.annotations):
            return src
        out, at = [], 0
        for m in _CODE_CALL.finditer(src):
            if m.start() < at or m["macro"] is None or m["macro"] not in self.annotations:
                continue
            end = _close_paren(src, m.end() - 1)
            if end is not None:
                out += [src[at : m.start()], blank(src[m.start() : end])]
                at = end
        return b"".join(out) + src[at:] if out else src

    def _specifiers(self, src: bytes) -> bytes:
        if not self.specifiers:
            return src
        out, at, pos = [], 0, 0
        while m := _CODE_WORD.search(src, pos):
            pos = m.end()
            name = m["macro"]
            if name is None:
                continue
            replacement = self.specifiers.get(name)
            if replacement is None:
                # A failed alternative never consumed the word. SKIP can still start inside it, e.g. at the R in u8R.
                pos = m.start() + 1
                continue
            out += [src[at : m.start()], replacement]
            at = pos
        return b"".join(out) + src[at:] if out else src

    def _class_exports(self, src: bytes) -> bytes:
        if not self.exports:
            return src
        return _CLASS_MACROS.sub(self._without_exports, src)

    def _without_exports(self, m: re.Match[bytes]) -> bytes:
        if not all(w in self.exports for w in m.group(3).split()):
            return m.group(0)
        return m.group(1) + m.group(2) + b" " * len(m.group(3))
