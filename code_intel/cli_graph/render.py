"""Terminal tables for the human CLI. Uses rich when present (it ships with ``mcp[cli]``), plain columns otherwise."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from code_intel.cli_graph.queries import TIER_KEYS
from code_intel.constants import ASIDE_KINDS
from code_intel.mcp.formatting import (
    MAY_BE_LOADED,
    EveryLine,
    by_title,
    entry_source,
    field_label,
    field_places,
    files_not_imported_heading,
    format_places,
    format_self_calls,
    lines_left,
    notes_of,
    users_of_values,
    with_values,
)
from code_intel.mcp.tools.impact import how_through, through_text, tier_limits
from code_intel.mcp.tools.own_uses import outside_of, own_uses_line
from code_intel.models import is_unnamed

_DIRECT = ("will_break", "may_not_fit", "uses_it")

try:  # rich comes with mcp[cli] (via typer); keep a plain fallback so the CLI never depends on it.
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    _HAS_RICH = True
except ImportError:  # pragma: no cover - exercised only without rich
    _HAS_RICH = False

TIER_LABEL = {key: tier for tier, key in TIER_KEYS.items()}
TIER_STYLE = {"will_break": "bold red", "may_not_fit": "yellow", "uses_it": None, "likely_affected": "yellow", "may_need_testing": "cyan"}


def label(sym: dict[str, Any]) -> str:
    """``Class.method`` for a method (from the node id ``path:Class.method:Kind``), else the name."""
    nid = sym.get("id") or ""
    parts = nid.rsplit(":", 2)
    if not is_unnamed(nid, sym.get("name") or "") and len(parts) == 3 and parts[2] in ("Method", "Function", "Class") and parts[1]:
        return parts[1]
    return sym.get("name") or nid


def loc(sym: dict[str, Any]) -> str:
    fp = sym.get("file_path") or ""
    line = sym.get("start_line")
    return f"{fp}:{line}" if line is not None else fp


class Out:
    """A thin printer: rich tables on a terminal, aligned plain text when piped or without rich."""

    def __init__(self, color: bool | None = None) -> None:
        self.rich = _HAS_RICH
        if self.rich:
            tty = sys.stdout.isatty()
            width = None if tty else int(os.environ.get("COLUMNS", "160"))
            no_color = color is False or (color is None and (not tty or os.environ.get("NO_COLOR")))
            self.console = Console(width=width, no_color=bool(no_color), highlight=False, soft_wrap=False)

    def line(self, text: str = "", style: str | None = None) -> None:
        if self.rich:
            self.console.print(text, style=style, markup=False, emoji=False)  # a node id can hold ``:key:``
        else:
            print(text)

    def command(self, text: str) -> None:
        """A command to copy: one line, however narrow the window is."""
        if self.rich:
            self.console.print(f"  {text}", style="dim", markup=False, emoji=False, soft_wrap=True)
        else:
            print(f"  {text}")

    def styled(self, *parts: str | tuple[str, str]) -> None:
        """One line of texts, some with a style. A text is printed as it is: brackets in a path (``app/[slug]``) are no markup."""
        if self.rich:
            self.console.print(Text.assemble(*parts))
        else:
            print("".join(part if isinstance(part, str) else part[0] for part in parts))

    def table(self, title: str, headers: list[str], rows: list[list[Any]], styles: Sequence[str | None] | None = None,
              more: int = 0) -> None:
        if not rows:
            return
        if self.rich:
            t = Table(title=Text(title, style="bold"), title_justify="left", show_edge=False, pad_edge=False,
                      header_style="dim")
            for h in headers:
                t.add_column(h, overflow="fold")
            for i, r in enumerate(rows):
                t.add_row(*[Text("" if c is None else str(c)) for c in r], style=(styles[i] if styles else None))
            self.console.print(t)
        else:
            print(title)
            cells = [headers] + [[("" if c is None else str(c)) for c in r] for r in rows]
            widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
            for row in cells:
                print("  " + "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())
        if more:
            self.line(f"  ...and {more} more (--limit, or --json for everything)", style="dim")
        self.line()


def render_candidates(out: Out, message: str, cands: list[dict[str, Any]], limit: int = 15) -> None:
    out.line(message, style="yellow")
    rows = [[i, c.get("kind", ""), c.get("name", ""), loc(c), c.get("callers", ""), c.get("id") or ""]
            for i, c in enumerate(cands[:limit], 1)]
    users = "users" if cands and cands[0].get("kind") in ASIDE_KINDS else "callers"
    out.table("", ["#", "kind", "name", "where", users, "id"], rows, more=max(0, len(cands) - limit))


def _via(row: Mapping[str, Any]) -> str:
    """The link of a row, with the interface's method when it is only what a call to that one may run."""
    via = f"{row['via']}, {through_text(row['through'])}" if "through" in row else row["via"]
    return f"{via}, possible" if row.get("possible") else via


def _entry(s: dict[str, Any]) -> str:
    return entry_source(s.get("alive_reason") or "", s.get("file_path") or "", s.get("start_line"), s.get("object_export_line"))


def render_impact(out: Out, d: dict[str, Any], limit: int) -> None:
    from code_intel.mcp.tools.unexplained import Unexplained, whole  # here: no other table needs the search

    s = d["symbol"]
    c = d["counts"]
    total = sum(c.values())
    out.styled((f"Impact of {s.get('kind', '')} {s.get('qualified_name') or s.get('name')}", "bold"), "  ", (loc(s), "dim"))
    summary = "  ".join(f"{n} {TIER_LABEL[k].lower()}" for k, n in c.items() if n)
    within = "" if d["depth"] is None else f" within {d['depth']} hop{'' if d['depth'] == 1 else 's'}"
    out.line(f"{total} dependents{within}" + (f": {summary}" if summary else ""))
    if recursion := format_self_calls(s["file_path"], d.get("calls_itself", ())):
        out.line(recursion)
    if d["whole"]:
        out.line(f"{whole('', [row for rows in d['tiers'].values() for row in rows], d['asked_by_text'], bool(d['only_have_its_name'] or d['only_have_a_users_name']))}.")
    if entry := _entry(s):
        out.line(entry)
    if total == 0 and not entry and not s.get("is_test"):
        note = "No dependents in the graph. Dynamic dispatch, string lookups and callers outside this repo are not tracked."
        if "public_api" in (s.get("alive_reason") or "") or "exported" in (s.get("alive_reason") or ""):
            note += " It is public API: outside callers are likely."
        out.line(note, style="dim")
    out.line()
    most_of = tier_limits(limit, c["uses_it"])
    direct = [r for rows, most in zip(d["tiers"].values(), most_of, strict=True) for r in rows[:most] if r["depth"] == 1]
    its = EveryLine.of(sorted(direct, key=lambda r: r["is_test"]))  # the lines of tests have what is left
    of_shape = EveryLine.of(d["needs_only_its_shape"][:limit])
    for (key, rows), most in zip(d["tiers"].items(), most_of, strict=True):
        if not rows:
            continue
        shown = rows[:most]
        out.table(
            f"{TIER_LABEL[key]} ({len(rows)})", ["symbol", "kind", "where", "at", "depth", "via", "conf"],
            [[label(r), r["kind"], loc(r), its.at.get(r["id"]) or format_places(r.get("called_at", [])), r["depth"], _via(r), f"{r['confidence']:.2f}"] for r in shown],
            styles=[TIER_STYLE[key]] * len(shown), more=len(rows) - len(shown),
        )
    if d["needs_only_its_shape"]:
        shown = d["needs_only_its_shape"][:limit]
        out.table(f"Needs only its shape, runs nothing ({len(d['needs_only_its_shape'])})", ["symbol", "kind", "where", "at", "via"],
                  [[label(r), r["kind"], loc(r), of_shape.at[r["id"]], _via(r)] for r in shown],
                  more=len(d["needs_only_its_shape"]) - len(shown))
    if told := lines_left(its.left + of_shape.left, s["id"]) + Unexplained(*(d[part] for part in Unexplained._fields)).told():
        out.line("\n".join(told).lstrip("\n"))
        out.line()
    if d["callees"]:
        shown = d["callees"][:limit]
        out.table(f"Calls into ({len(d['callees'])})", ["symbol", "kind", "where", "conf"],
                  [[r["name"] + (f" ({how_through(r)})" if "through" in r else ""), r["kind"], loc(r),
                    f"{r['confidence']:.2f}"] for r in shown],
                  more=len(d["callees"]) - len(shown))
    if d["tests"]:
        out.styled(("Tests that reach it:", "bold"), " " + ", ".join(d["tests"][:10])
                   + (f" (+{len(d['tests']) - 10} more)" if len(d["tests"]) > 10 else ""))
    elif not s.get("is_test"):
        out.line("Tests that reach it: none found in the graph", style="yellow")
    if d["top_files"]:
        out.styled(("Files most likely to change with it:", "bold"), " " + ", ".join(d["top_files"]))


def _first(places: list[str], most: int = 3) -> str:
    return ", ".join(places[:most]) + (f" +{len(places) - most}" if len(places) > most else "")


def render_callers(out: Out, d: dict[str, Any], limit: int) -> None:
    s = d["symbol"]
    is_field = s.get("kind") in ASIDE_KINDS
    title = f"{'Users' if is_field else 'Callers'} of {s.get('kind', '')} {s.get('qualified_name') or s.get('name')}"
    out.styled((title, "bold"), "  ", (loc(s), "dim"))
    if recursion := format_self_calls(s["file_path"], d.get("calls_itself", ())):
        out.line(recursion)
    if d["own_uses"]:
        out.line(own_uses_line(s["id"], d["own_uses"]))
    entry = _entry(s)
    if not d["callers"] and not d.get("calls_itself"):
        if entry and not is_field:
            out.line(f"No callers{outside_of(s['id'], bool(d['own_uses']))} in this project are recorded.", style="dim")
        else:
            none = "Nobody in the graph sets or reads it" if is_field else f"No callers{outside_of(s['id'], bool(d['own_uses']))} in the graph"
            out.line(f"{none} (dynamic dispatch and callers outside this repo are not tracked).", style="dim")
    if entry:
        out.line(entry)
    title = f"{d['count']} {'set or read it' if is_field else 'callers'}" + (f", {d['may_call']} of them only may call it" if d["may_call"] else "")
    _dependents(out, s, title, ("user" if is_field else "caller", "calls"), d["callers"], limit)
    if d.get("calls_itself") and not d["callers"]:
        out.line(title)
    referring = len({r["id"] for r in d["references"]})
    _dependents(out, s, f"{referring} refer to it in other ways", ("symbol", "refers to"), d["references"], limit)


def _dependents(out: Out, s: dict[str, Any], title: str, ends: tuple[str, str], rows: list[dict[str, Any]], limit: int) -> None:
    """*ends*: the headers of who depends and, for a class, of what in it that one depends on."""
    shown = rows[:limit]
    show_target, show_values = any(r["target"] != s.get("name") for r in shown), any(r.get("values") for r in shown)
    headers = [ends[0], "kind", "where", "at", "via", "conf"] + ([ends[1]] if show_target else []) + (["sets it to"] if show_values else [])
    out.table(
        title, headers,
        [[label(r), r["kind"], loc(r), format_places(at := r.get("called_at", []), len(at)), _via(r), f"{r['confidence']:.2f}"] + ([r["target"]] if show_target else [])
         + ([", ".join(value for _, value in r.get("values", ()))] if show_values else [])
         for r in shown],
        styles=["dim" if r.get("is_test") else None for r in shown], more=len(rows) - len(shown),
    )
    for r in shown:
        if r.get("why"):
            out.line(f"{label(r)} may call {r['target']}: {r['why']}", style="dim")


def render_where(out: Out, d: dict[str, Any]) -> None:
    rows = d["definitions"]
    if not rows:
        out.line(f"No definition named {d['query']!r} in the graph.", style="yellow")
        return
    how = {"name": "", "qualified": " (qualified name)", "name-ci": " (case-insensitive)", "substring": " (name contains it)"}
    out.table(
        f"{d['total']} definition(s) of {d['query']!r}{how.get(d['match'], '')}",
        ["kind", "name", "where", "callers", "status", "id"],
        [[r["kind"], label(r), loc(r), r["callers"], ("test" if r["is_test"] else r["dead_status"]), r["id"]] for r in rows],
        styles=["red" if r["dead_status"] == "dead" else ("dim" if r["is_test"] else None) for r in rows],
        more=d["total"] - len(rows),
    )


#: The tiers ``code-intel dead`` lists: (title, key in the data, row style). Unreachable: only dead code refers to
#: these, so they are deleted together with it (docs/decisions/0072-dead-code-tiers.md).
#: (title, data key, row style) of each listed dead-code tier, in order
DEAD_TIERS: tuple[tuple[str, str, str | None], ...] = (
    ("Confirmed dead", "confirmed", "red"),
    ("Unreachable (only dead code refers to these)", "unreachable", "yellow"),
)


def render_dead(out: Out, d: dict[str, Any], limit: int, show_possibly: bool) -> None:
    """``code-intel dead``: the counts, then each tier's symbols grouped by file, cut at *limit* per tier."""
    c = d["counts"]
    scope = f" under {d['path']}" if d["path"] else ""
    unreachable = f", {c['unreachable']} unreachable" if c["unreachable"] else ""
    out.styled((f"Dead code{scope}:", "bold"), f" {c['confirmed']} confirmed{unreachable}, {c['possibly']} possibly dead")
    out.line()
    for title, key, style in DEAD_TIERS:
        if key == "confirmed" or c[key]:
            shown = d[key][:limit]
            out.table(f"{title} ({c[key]})", ["symbol", "kind", "where", "why"], [_dead_row(r) for r in shown],
                      styles=[style] * len(shown), more=c[key] - len(shown))
    if files := d["files_not_imported"]:
        shown = [[file["file_path"], ", ".join(file["exports"])] for file in files[:limit]]
        out.line(files_not_imported_heading(len(files)), style="bold")  # wider than the table may be
        out.table("", ["file", "exports of which no use is seen"], shown, more=len(files) - len(shown))
        out.line(MAY_BE_LOADED, style="dim")
        out.line()
    _render_possibly(out, d, limit, show_possibly)


def _render_possibly(out: Out, d: dict[str, Any], limit: int, show: bool) -> None:
    count = d["counts"]["possibly"]
    if show:
        shown = d["possibly"][:limit]
        out.table(f"Possibly dead ({count})", ["symbol", "kind", "where", "status", "why"],
                  [[label(r), r["kind"], loc(r), r["status"], r.get("dead_detail") or r.get("dead_reason") or ""]
                   for r in shown], more=count - len(shown))
    elif count:
        out.line(f"{count} possibly-dead symbols hidden (--possibly to list them).", style="dim")


def _dead_row(r: dict[str, Any]) -> list[Any]:
    return [label(r), r["kind"], loc(r), r.get("dead_evidence") or r.get("dead_reason") or ""]


def _named_in(refs: list[dict[str, Any]]) -> str:
    """The files that name a removed symbol, each with its lines: all of them have to change."""
    return "; ".join(
        f"{ref['file_path']}:{format_places([[line] for line in ref['lines']])}{ref.get('where', '')}" if ref["lines"] else ref["file_path"] for ref in refs
    )


def render_report(out: Out, r: dict[str, Any], limit: int) -> None:
    c = r["counts"]
    changed = with_values(f"{c['changed']} changed symbols", r.get("fields") or [])
    used = users_of_values(r.get("fields") or [])
    out.styled(("Diff impact", "bold"), " ", (r["spec"], "dim"),
               f": {changed} in {c['files']} files; {c['affected']} dependents (",
               (f"{c['will_break']} will break", "bold red"), ", ", (f"{c['may_not_fit']} may not fit", "yellow"), ", ",
               f"{c['uses_it']} use it directly, ", (f"{c['likely_affected']} likely", "yellow"), ", ",
               (f"{c['may_need_testing']} may need testing", "cyan"), f"); {c['outside_callers']} callers outside the diff{f'; {used}' if used else ''}")
    for note in r.get("notes", []):
        out.line(f"Note: {note}", style="yellow")
    out.line()
    if not r["changed"] and not r.get("removed") and not r.get("fields"):
        out.line("No changed functions, methods or classes in the graph (is the graph built at this commit?).", style="dim")
        if r["tests"]:
            _render_tests(out, r)
        return
    # Most-called first: what survives the row limit is what matters most.
    removed = [x for x in r.get("removed", []) if x["referenced_by"]]
    if removed:
        out.table(f"Removed, but still referenced ({len(removed)})", ["symbol", "was defined", "still named in"],
                  [[x["name"], f"{x['file_path']}:{x['old_line']} (old)", _named_in(x["referenced_by"])] for x in removed[:limit]],
                  styles=["bold red"] * min(limit, len(removed)), more=max(0, len(removed) - limit))
    rebound = [x for x in r.get("removed", []) if x.get("rebound")]
    if rebound:
        out.table(f"Removed, and another definition answers now ({len(rebound)})", ["name", "was defined", "used at"],
                  [[x["name"], f"{x['file_path']}:{x['old_line']} (old)", _named_in(x["rebound"])] for x in rebound[:limit]],
                  styles=["yellow"] * min(limit, len(rebound)), more=max(0, len(rebound) - limit))
    unclear = [x for x in r.get("removed", []) if x.get("unclear")]
    if unclear:
        out.table(f"Unclear uses of removed names ({c['unclear_uses']}): check these",
                  ["name", "was defined", "used at"],
                  [[x["name"], f"{x['file_path']}:{x['old_line']} (old)", _named_in(x["unclear"])] for x in unclear[:limit]],
                  styles=["yellow"] * min(limit, len(unclear)), more=max(0, len(unclear) - limit))
    for title, fields in by_title(r.get("fields") or []):
        of_class = bool(fields[0]["class"])  # for the name of a value nobody searched
        kinds = ("set_at", "read_at", *(["named_at"] if of_class else []))
        named = ", and where else code has the name, which proves nothing" if of_class else ""
        out.table(f"{title} ({len(fields)}): by the links of the graph{named}",
                  ["field" if of_class else "value", "change", "set at", "read at", *(["only named at"] if of_class else [])],
                  [[field_label(x), x["change"], *("not known" if x[kind] is None else _first(field_places(x, kind)) for kind in kinds)]
                   for x in fields[:limit]], more=max(0, len(fields) - limit))
    shown = sorted(r["changed"], key=lambda s: (-(s["callers"] or 0), s["file_path"], s["start_line"] or 0))[:limit]
    out.table(f"Changed symbols ({c['changed']})", ["symbol", "kind", "where", "change", "lines", "callers"],
              [[label(s), s["kind"], loc(s), s["change"], s["lines_changed"], s["callers"]] for s in shown],
              more=c["changed"] - len(shown))
    oc = r["outside_callers"]
    if oc:
        shown = oc[:limit]
        why = any(x["why"] for x in shown)
        out.table(f"Callers outside the diff ({len(oc)}): check these", ["caller", "where", "at", "tier", *(["why"] if why else []), "calls", "via"],
                  [[label(x), loc(x), format_places(x.get("called_at", [])), TIER_LABEL[x["tier"]], *([x["why"]] if why else []),
                    ", ".join(x["reaches"][:3]), x["via"]] for x in shown],
                  styles=[TIER_STYLE[x["tier"]] for x in shown], more=len(oc) - len(shown))
    # The direct ones outside the diff are listed above. What is left of the first three tiers is direct, inside the diff.
    rest = {key: [x for x in rows if x["depth"] > 1 or x["in_diff"]] for key, rows in r["tiers"].items()}
    for (key, rows), most in zip(rest.items(), tier_limits(limit, sum(len(rest[tier]) for tier in _DIRECT)), strict=True):
        if not rows:
            continue
        shown = rows[:most]
        out.table(f"{TIER_LABEL[key]}, {'in the diff' if key in _DIRECT else 'indirect'} ({len(rows)})", ["symbol", "where", "at", "depth", "reaches"],
                  [[label(x), loc(x), format_places(x.get("called_at", [])), x["depth"], ", ".join(x["reaches"][:3])] for x in shown],
                  styles=[TIER_STYLE[key]] * len(shown), more=len(rows) - len(shown))
    if r["dead_code"]:
        out.table(f"Dead code in the diff ({len(r['dead_code'])})", ["symbol", "where", "new?"],
                  [[label(x), loc(x), "new" if x["new"] else "existing"] for x in r["dead_code"][:limit]],
                  styles=["red"] * min(limit, len(r["dead_code"])), more=max(0, len(r["dead_code"]) - limit))
    if r["hubs"]:
        out.table(f"Hubs touched ({len(r['hubs'])})", ["symbol", "where", "callers", "tests"],
                  [[label(x), loc(x), x["callers"], "NONE" if x["untested"] else ", ".join(x["tests"][:2])]
                   for x in r["hubs"][:limit]],
                  styles=["bold red" if x["untested"] else None for x in r["hubs"][:limit]])
    _render_tests(out, r)


def _render_tests(out: Out, r: dict[str, Any]) -> None:
    if r["tests"]:
        run, by_hand, left_out = (r["test_commands"][key] for key in ("run", "by_hand", "left_out"))
        shown = r["tests"][:len(r["tests"]) - left_out]
        out.styled(("Tests to run:", "bold"), " " + " ".join(shown) + (f" (+{left_out} more)" if left_out else ""))
        for command in run:
            out.command(command)
        for note in notes_of(dict.fromkeys(run, "") | r["test_commands"]["notes"]):
            out.line(note, style="dim")
        if by_hand:
            out.line(f"  by hand: {' '.join(by_hand)}", style="dim")
    else:
        out.line("Tests to run: none reach the changed symbols in the graph.", style="yellow")
