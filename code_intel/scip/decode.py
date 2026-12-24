"""Decode a SCIP index (https://github.com/scip-code/scip): a small protobuf wire-format reader, no dependency.

Moved here from ``eval/scip_oracle.py`` (written on the native-languages lane), so that product code (precise mode,
``code-intel build --scip``) and the SCIP oracles share one decoder: ``eval/`` is not part of the wheel. The oracle
re-exports every name below, so its adapters keep using ``eval.scip_oracle.load_index`` and friends. The only change
is the type of :func:`_fields`'s values (for the type ratchet).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# -- protobuf wire format ------------------------------------------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if b < 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield (field number, wire type, value) for one message; value is int (varint) or bytes (length-delimited).

    The value is typed ``Any``: which of the two it is follows from the field number in the SCIP schema, which the
    callers switch on and a type checker cannot see (``int | bytes`` would need a cast at every one of ~20 reads)."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
            yield num, wt, v
        elif wt == 2:
            ln, i = _varint(buf, i)
            yield num, wt, buf[i : i + ln]
            i += ln
        elif wt == 1:
            yield num, wt, buf[i : i + 8]
            i += 8
        elif wt == 5:
            yield num, wt, buf[i : i + 4]
            i += 4
        else:  # groups are not used by SCIP
            raise ValueError(f"unsupported wire type {wt}")


def _ints(wt: int, v) -> list[int]:
    if wt == 0:
        return [_signed32(v)]
    out, i = [], 0
    while i < len(v):
        x, i = _varint(v, i)
        out.append(_signed32(x))
    return out


def _signed32(x: int) -> int:
    x &= 0xFFFFFFFFFFFFFFFF
    return x - (1 << 64) if x >= 1 << 63 else x


# -- SCIP model ----------------------------------------------------------------------------------------------------

DEFINITION, IMPORT = 0x1, 0x2
_UNITS = {1: ("utf-8", 1), 2: ("utf-16-le", 2), 3: ("utf-32-le", 4)}  # PositionEncoding -> how to write a text, and the bytes of one unit


def _characters(text: str, column: int, unit: int) -> int:
    code, size = _UNITS[unit]
    return len(text.encode(code, "replace")[: size * column].decode(code, "replace"))


@dataclass
class Occurrence:
    """One occurrence of a symbol in a document: its range (0-based lines and columns; a one-line range has
    ``end_line == line``), the symbol, its role bits (``DEFINITION``, ``IMPORT``, ...) and, when the indexer gives
    it, its enclosing range."""

    line: int  # 0-based
    col: int
    end_line: int
    end_col: int
    symbol: str
    roles: int
    enclosing: tuple[int, int, int, int] | None = None  # enclosing_range, when the indexer emits it

    @property
    def is_definition(self) -> bool:
        """The ``DEFINITION`` role bit is set: this occurrence defines its symbol."""
        return bool(self.roles & DEFINITION)


@dataclass
class SymbolInfo:
    """What the index says about one symbol: its kind (SCIP's enum value; 0 when not given), display name, enclosing
    symbol and relationships."""

    symbol: str
    kind: int = 0
    display_name: str = ""
    enclosing_symbol: str = ""
    relationships: list[tuple[str, int]] = field(default_factory=list)  # (symbol, flags bit0 ref, 1 impl, 2 typedef, 3 def)


@dataclass
class Document:
    """One source file of the index: its path as the index gives it, its language, and its occurrences and symbols in
    the index's order."""

    path: str
    language: str = ""
    occurrences: list[Occurrence] = field(default_factory=list)
    symbols: list[SymbolInfo] = field(default_factory=list)
    position_encoding: int = 0  # what its columns count (`_UNITS`); 0 when the indexer does not say

    def columns(self, occ: Occurrence, text: str) -> tuple[int, int] | None:
        """Where *occ* begins and ends in its line, the *text*, in characters. An indexer that does not say what it counts
        (scip-python) is asked by the text: only counted rightly does the range hold the name. None where that does not tell."""
        if text[: occ.end_col].isascii():
            return occ.col, occ.end_col
        said = self.position_encoding in _UNITS
        found = {
            (_characters(text, occ.col, unit), _characters(text, occ.end_col, unit))
            for unit in ([self.position_encoding] if said else _UNITS)
        }
        if len(found) > 1:
            found = {(start, end) for start, end in found if text[start:end] == descriptor_name(occ.symbol)}
        return found.pop() if len(found) == 1 else None


@dataclass
class ScipIndex:
    """A whole index: the indexer's name and version, the project root as the index gives it, the documents, and the
    external symbols, as far as the indexer lists them."""

    tool: str = ""
    version: str = ""
    project_root: str = ""
    documents: list[Document] = field(default_factory=list)
    external_symbols: list[SymbolInfo] = field(default_factory=list)


def _range(vals: list[int]) -> tuple[int, int, int, int]:
    if len(vals) == 3:
        return vals[0], vals[1], vals[0], vals[2]
    if len(vals) == 4:
        return vals[0], vals[1], vals[2], vals[3]
    raise ValueError(f"bad SCIP range {vals}")


def _typed_range(buf: bytes, multi_line: bool) -> list[int]:
    """A typed range submessage (newer indexers, e.g. scip-java 0.14): single-line {1 line, 2 start col, 3 end col},
    multi-line {1 start line, 2 start col, 3 end line, 4 end col}; proto3 omits zero subfields."""
    vals = [0, 0, 0, 0] if multi_line else [0, 0, 0]
    for num, wt, v in _fields(buf):
        if wt == 0 and 1 <= num <= len(vals):
            vals[num - 1] = v
    return vals


def _occurrence(buf: bytes) -> Occurrence:
    rng: list[int] = []
    enc: list[int] = []
    typed_rng: list[int] = []
    typed_enc: list[int] = []
    symbol, roles = "", 0
    for num, wt, v in _fields(buf):
        if num == 1:
            rng.extend(_ints(wt, v))
        elif num == 2:
            symbol = v.decode("utf-8", "replace")
        elif num == 3:
            roles = v
        elif num == 7:
            enc.extend(_ints(wt, v))
        elif num in (8, 9) and wt == 2:
            typed_rng = _typed_range(v, num == 9)
        elif num in (10, 11) and wt == 2:
            typed_enc = _typed_range(v, num == 11)
    sl, sc, el, ec = _range(rng or typed_rng)
    enc = enc or typed_enc
    return Occurrence(sl, sc, el, ec, symbol, roles, _range(enc) if enc else None)


def _symbol_info(buf: bytes) -> SymbolInfo:
    info = SymbolInfo("")
    for num, _wt, v in _fields(buf):
        if num == 1:
            info.symbol = v.decode("utf-8", "replace")
        elif num == 5:
            info.kind = v
        elif num == 6:
            info.display_name = v.decode("utf-8", "replace")
        elif num == 8:
            info.enclosing_symbol = v.decode("utf-8", "replace")
        elif num == 4:
            sym, flags = "", 0
            for rn, _rwt, rv in _fields(v):
                if rn == 1:
                    sym = rv.decode("utf-8", "replace")
                elif 2 <= rn <= 5 and rv:
                    flags |= 1 << (rn - 2)
            info.relationships.append((sym, flags))
    return info


def _document(buf: bytes) -> Document:
    doc = Document("")
    for num, _wt, v in _fields(buf):
        if num == 1:
            doc.path = v.decode("utf-8", "replace")
        elif num == 4:
            doc.language = v.decode("utf-8", "replace")
        elif num == 2:
            doc.occurrences.append(_occurrence(v))
        elif num == 3:
            doc.symbols.append(_symbol_info(v))
        elif num == 6:
            doc.position_encoding = v
    return doc


def load_index(path: str | Path) -> ScipIndex:
    """Decode the SCIP file at ``path``, reading only the fields the classes above hold and skipping the rest.

    Raises ValueError on a wire type SCIP does not use, an occurrence whose range (required) or enclosing range
    (optional) is not 3 or 4 numbers, or a tool name, version or project root that is not UTF-8; IndexError when the
    data ends inside a varint. A file cut short inside a string or submessage is not detected: it decodes to a partial
    index or fails with one of those errors. A field with an unexpected wire type can raise TypeError or
    AttributeError."""
    data = Path(path).read_bytes()
    index = ScipIndex()
    for num, _wt, v in _fields(data):
        if num == 1:
            for mn, _mwt, mv in _fields(v):
                if mn == 2:
                    for tn, _twt, tv in _fields(mv):
                        if tn == 1:
                            index.tool = tv.decode()
                        elif tn == 2:
                            index.version = tv.decode()
                elif mn == 3:
                    index.project_root = mv.decode()
        elif num == 2:
            index.documents.append(_document(v))
        elif num == 3:
            index.external_symbols.append(_symbol_info(v))
    return index


# -- symbol grammar ------------------------------------------------------------------------------------------------


def is_local(symbol: str) -> bool:
    """A document-local symbol (``local <id>``): it means nothing outside its document."""
    return symbol.startswith("local ")


def descriptor_class(symbol: str) -> str:
    """The SCIP descriptor suffix class of a global symbol's last descriptor.

    ``().`` method · ``#`` type · ``.`` term · ``!`` macro · ``/`` namespace · ``[..]`` type-parameter ·
    ``(..)`` parameter · ``:`` meta. Backtick-escaped names are handled.
    """
    s = re.sub(r"`(?:[^`]|``)*`", "x", symbol)
    if s.endswith(")."):
        return "method"
    if s.endswith("#"):
        return "type"
    if s.endswith("!"):
        return "macro"
    if s.endswith("/"):
        return "namespace"
    if s.endswith("]"):
        return "type_parameter"
    if s.endswith(")"):
        return "parameter"
    if s.endswith(":"):
        return "meta"
    if s.endswith("."):
        return "term"
    return "unknown"


def descriptor_name(symbol: str) -> str:
    """The bare name of a global symbol's last descriptor (``Foo#bar().`` -> ``bar``)."""
    s = symbol.rstrip("./#!:")
    if s.endswith(")"):  # method disambiguator "(+1)" or a parameter "(x)"
        depth, i = 0, len(s) - 1
        while i >= 0:
            depth += {")": 1, "(": -1}.get(s[i], 0)
            if depth == 0:
                break
            i -= 1
        s = s[:i]
    s = s.rstrip("./#!:")
    m = re.search(r"`((?:[^`]|``)*)`$", s)
    if m:
        return m.group(1).replace("``", "`")
    m = re.search(r"([A-Za-z0-9_$+\-]+)$", s)
    return m.group(1) if m else s
