"""Shared markdown formatting helpers for MCP tool responses.

Provides consistent symbol reference formatting, compact markdown tables, and
count headers used across all three tools (query, context, impact).
"""

from __future__ import annotations

import json
import re
import shlex
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple, Self

from code_intel.constants import PYTHON_PROTOCOL_ENTRY
from code_intel.graph import CONFIDENT, Place
from code_intel.models import is_unnamed

#: A field's key, and how a reply shows its value.
ShownField = tuple[str, Callable[[Any], str]]


def format_symbol_ref(name: str, file_path: str, start_line: int | None) -> str:
    """Format a symbol reference with file path and optional line number.

    Examples:
        >>> format_symbol_ref("handle_upload", "shop_app/api/upload.py", 45)
        'handle_upload [shop_app/api/upload.py:45]'
        >>> format_symbol_ref("UserModel", "models/user.py", None)
        'UserModel [models/user.py]'
    """
    if start_line is not None:
        return f"{name} [{file_path}:{start_line}]"
    return f"{name} [{file_path}]"


def entry_source(reason: str, file: str, line: int | None, export_line: int | None = None) -> str:
    """How a framework or an importer reaches a symbol via its source."""
    mark = f"{file}:{line}" if line is not None else file
    prefix = "alive_framework: "
    if reason.startswith(prefix):
        actor, sep, why = reason[len(prefix) :].partition(": ")
        if sep and why.startswith(("loads ", "may load ")):
            named = f"{actor.capitalize()} {why}"
            return named + (f" at {mark}" if " via " not in why else "")
        return f"Framework entry via {actor}{f' ({why})' if sep else ''} at {mark}"
    if reason.startswith(f"alive_dunder: {PYTHON_PROTOCOL_ENTRY}"):
        return reason.removeprefix("alive_dunder: ")
    if export_line is not None:
        return f"Available to importers through the object exported at {file}:{export_line}"
    return ""


def stored_entry_source(metadata: str | None, file: str, line: int | None) -> str:
    try:
        marks = json.loads(metadata) if metadata else {}
    except (TypeError, ValueError):
        return ""
    return entry_source(marks.get("alive_reason") or "", file, line, marks.get("object_export_line"))


def _place_counts(places: Sequence[Place]) -> Counter[tuple[int, bool]]:
    return Counter((line, len(more) > 1 and more[1] < CONFIDENT) for line, *more in places)


def visible_place_lines(places: Sequence[Place], most: int = 10) -> set[int]:
    """The source lines `format_places` actually names before its display limit."""
    return {line for line, _ in list(_place_counts(places))[:most]}


def format_places(places: Sequence[Place], most: int = 10, *, path: str = "") -> str:
    """The lines of the calls that a link stands for: ``5, 8 (2 times), 11 (uncertain)``. Of many the first *most*, and how
    many places there are."""
    lines = _place_counts(places)
    prefix = f"{path}:" if path else ""
    shown = [f"{prefix}{line}{f' ({n} times)' if n > 1 else ''}{' (uncertain)' if unsure else ''}" for (line, unsure), n in lines.items()]
    return ", ".join(shown[:most]) + (f", ... ({len(places)} places)" if len(shown) > most else "")


def format_self_calls(path: str, places: Sequence[Place]) -> str:
    if not places:
        return ""
    return "Calls itself at " + format_places(places, len(places), path=path)


#: The characters for the lines of direct users beyond the first ten of each.
ROOM_OF_LINES = 3_000


class EveryLine(NamedTuple):
    """The lines of the direct users of a symbol, for who changes it edits each."""

    at: dict[str, str]  # by id of the user, as :func:`format_places` writes them
    left: Counter[str]  # by file, how many had no room

    @classmethod
    def of(cls, users: Iterable[Mapping[str, Any]], room: int = ROOM_OF_LINES) -> Self:
        """All of them, the first users first, as far as there is ``room`` beyond ten lines each."""
        at, left = dict[str, str](), Counter[str]()
        for user in users:
            places = user.get("called_at", ())
            first, every = format_places(places), format_places(places, len(places))
            if len(every) - len(first) > room:
                most = max(bisect_right(range(len(places)), len(first) + room, lo=10, key=lambda n: len(format_places(places, n))) - 1, 10)
                every, lines = format_places(places, most), len({place[0] for place in places})
                left[user["file_path"]] += max(lines - most, 0)
            room -= max(len(every) - len(first), 0)
            at[user["id"]] = every
        return cls(at, +left)


def lines_left(left: Counter[str], node_id: str) -> list[str]:
    """What an answer says of the lines that had no room, with the command that has them."""
    if not left:
        return []
    use = "uses" if left.total() == 1 else "use"
    command = f"code-intel impact {shlex.quote(node_id)} --json"
    return [f"\n{counted(left.total(), 'more line')} in {counted(len(left), 'file')} {use} it directly, `{command}` has them all."]


def doubtful_lines(places: Sequence[Place]) -> dict[int, bool]:
    """Each line of these calls, and whether what is called there is only possible."""
    doubtful: dict[int, bool] = {}
    for line, *more in places:
        doubtful[line] = doubtful.get(line, True) and len(more) > 1 and more[1] < CONFIDENT
    return doubtful


def format_symbol_table(rows: list[list[Any]], headers: list[str]) -> str:
    """Format rows as a compact markdown table.

    Args:
        rows: List of rows, each row a list of cell values.
        headers: Column header strings.

    Returns:
        A markdown table string.  Returns empty string if no rows.
    """
    if not rows:
        return ""

    str_rows = [[str(cell) for cell in row] for row in rows]
    col_widths = [len(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(cell))

    def _fmt_row(cells: list[str]) -> str:
        padded = [cell.ljust(col_widths[i]) if i < len(col_widths) else cell for i, cell in enumerate(cells)]
        return "| " + " | ".join(padded) + " |"

    lines = [
        _fmt_row(headers),
        "| " + " | ".join("-" * w for w in col_widths) + " |",
    ]
    for row in str_rows:
        lines.append(_fmt_row(row))

    return "\n".join(lines)


def present_fields(fields: Mapping[str, Any], shown: Iterable[ShownField]) -> list[str]:
    """``show(value)`` for each ``(key, show)`` in ``shown``, in that order, whose value in ``fields`` is truthy."""
    return [show(value) for key, show in shown if (value := fields.get(key, ""))]


def qualified_name_of(node_id: str, name: str = "") -> str:
    """The name part of a ``file_path:Name:Kind`` id -- ``Cart.add_item`` for a method -- which tools accept back; ``name`` where the id does
    not hold it."""
    if node_id.count(":") >= 2 and not is_unnamed(node_id, name):
        return node_id.rsplit(":", 1)[0].split(":", 1)[1]
    return name or node_id


def format_total_header(label: str, total: int, shown: int) -> str:
    """``## Callers (12)``, or ``## Callers (12, showing 10)`` when the list is cut: the count is always the total."""
    return f"## {label} ({total})" if shown >= total else f"## {label} ({total}, showing {shown})"


def stable_key(sym: dict) -> tuple:
    """One order for every symbol list the tools print: nearest hop first, then most certain, then path:line, then
    id. Query results come back in storage order, which differs between builds of the same graph; without a total
    order, equal-confidence ties (and which of them survive a LIMIT) leak that into the answer."""
    return (
        sym.get("depth") or 0,
        -(sym.get("path_confidence", sym.get("confidence")) or 0.0),
        sym.get("file_path") or "",
        sym.get("start_line") or 0,
        sym.get("id") or sym.get("name") or "",
    )


#: Said of the files whose code no import names in every answer about dead code, since a forgotten one is worth finding: what is known, and what is not
MAY_BE_LOADED = (
    "As far as is known: a framework or a tool may load them by their place, a page, a computed path or an alias of a bundler may name them; "
    "one that nothing or only a test loads is unused as a whole."
)


def files_not_imported_heading(count: int) -> str:
    return f"{count} file{'s' if count != 1 else ''} whose code no import in another TS, JS, Vue or Svelte file names, tests aside"


def field_label(entry: Mapping[str, Any]) -> str:
    """``Order.total``, and of a constant or a variable of a file ``conf.py:LIMIT``."""
    return f"{entry['class']}.{entry['name']}" if entry.get("class") else f"{entry['file_path']}:{entry['name']}"


def field_places(entry: Mapping[str, Any], *kinds: str) -> list[str]:
    """Where a changed field (an entry of ``pr.fields.changed_fields``) is set, read or only named: the places of these *kinds*
    (``set_at``, ``read_at``, ``named_at``), or all."""
    refs = [ref for kind in kinds or ("set_at", "read_at", "named_at") for ref in entry[kind] or ()]
    return [f"{ref['file_path']}:{line}{place_marks(ref)}" for ref in refs for line in ref["lines"]]


def place_marks(ref: Mapping[str, Any]) -> str:
    """What a place of a changed field says besides where it is: that it reads what is made from it, and that it may be another's."""
    said = [*([f"through {ref['through']}"] if ref.get("through") else ()), *(["possible"] if ref.get("possible") else ())]
    return f" ({', '.join(said)})" if said else ""


def with_values(symbols: str, fields: Iterable[Mapping[str, Any]]) -> str:
    """How many *symbols* changed (``3 changed symbols``), and how many constants and variables of a file have another value now."""
    values = sum(not entry["class"] for entry in fields)
    said = f"{values} changed value{'s' if values > 1 else ''}"
    return symbols if not values else said if symbols.startswith("0 ") else f"{symbols} and {said}"


def users_of_values(fields: Iterable[Mapping[str, Any]]) -> str:
    """At how many places one of these is set or read, in words: none of them is in a tier, and the count of these would say that nobody has it."""
    places = {place.partition(" (")[0] for entry in fields if not entry["class"] for place in field_places(entry, "set_at", "read_at")}
    return f"{counted(len(places), 'place')} {'uses' if len(places) == 1 else 'use'} a changed value" if places else ""


def by_title(fields: Iterable[Mapping[str, Any]]) -> list[tuple[str, list[Mapping[str, Any]]]]:
    """The changed fields of classes, and the constants and variables of files, each under its title."""
    of_class = [entry for entry in fields if entry["class"]]
    of_file = [entry for entry in fields if not entry["class"]]
    return [(title, found) for title, found in (("Changed fields", of_class), ("Changed values", of_file)) if found]


def because(row: Mapping[str, Any], names: Mapping[str, str] | None = None) -> str:
    """Why a direct user of what changed breaks, or may not fit: ``: `price`: its return type changed``. The same reason once."""
    said: dict[str, list[str]] = {}
    for changed, why in row.get("because", {}).items():
        said.setdefault(why, []).append(f"`{(names or {}).get(changed) or qualified_name_of(changed)}`")
    return "".join(f"; {', '.join(sorted(of))}: {why}" for why, of in said.items()).replace("; ", ": ", 1)


def format_changed_field(entry: Mapping[str, Any], most: int | None) -> str:
    """One changed field, or value of a file, in words, with the first *most* places of each kind (None: every one)."""

    def listed(at: list[str]) -> str:
        return ", ".join(at[:most]) + (f" (+{len(at) - most} more)" if most is not None and len(at) > most else "")

    named = field_places(entry, "named_at")
    if entry["set_at"] is None:
        said, other = "who reads it is not known from the graph", ""
    else:
        ways = [f"{does} at {listed(at)}" for does, kind in (("set", "set_at"), ("read", "read_at")) if (at := field_places(entry, kind))]
        said, other = "; ".join(ways) or "nobody in the graph sets or reads it", "other "
    if named:
        said += f"; {len(named)} {other}place{'s' if len(named) > 1 else ''} in code name{'' if len(named) > 1 else 's'} it, unproven: {listed(named)}"
    elif not other and entry["class"]:
        said += "; no code names it"
    return f"{field_label(entry)} {entry['change']}: {said}"


def counted(count: int, word: str) -> str:
    """``1 line``, ``2 lines``."""
    return f"{count} {word}" + ("" if count == 1 else "s")


def flat(text: str) -> str:
    """``text`` on one line: a name or path from the repository must not start an answer row of its own."""
    return " ".join(text.split())


def in_code(text: str) -> str:
    """A text of one line, inert: a code span, so markdown in it shows as text, and without the signs that a terminal obeys. The fence is one
    backtick longer than the longest run of backticks inside it (CommonMark)."""
    text = "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def shell_word(text: str) -> str:
    """*text* as one word on one line of a shell, whatever is in it. A quote keeps a line break in the word and still ends the line that somebody
    pastes, and a terminal takes Ctrl-C for its own: what is not printable is written ``$'a\\012b'``, which bash, zsh and ksh read (POSIX.1-2024,
    2.2.4, "Dollar-Single-Quotes"). There a quote is written so, too: the bash of macOS looks for ``!!`` before it knows this form, and ``\\'`` ends
    the quote for it. A plain zsh reads ``=ls`` as where the program ls is (EQUALS)."""
    if text.isprintable():
        quoted = shlex.quote(text)
        return f"'{text}'" if quoted == text and text.startswith("=") else quoted
    said = (c if c.isprintable() and c not in "\\'" else "".join(f"\\{b:03o}" for b in c.encode("utf-8", "surrogateescape")) for c in text)
    return f"$'{''.join(said)}'"


def notes_of(commands: Mapping[str, str]) -> list[str]:
    """What the readers of these commands have to know, a line for each, to stand apart from them: a command is alone on its line, since a plain zsh
    takes ``#`` for a word like any other and hands what follows to the program."""
    return [note if len(commands) == 1 else f"{in_code(command)}: {note}" for command, note in commands.items() if note]
