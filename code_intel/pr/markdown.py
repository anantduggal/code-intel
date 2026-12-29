"""The diff report as GitHub-flavoured markdown: the sticky pull-request comment (and ``code-intel prepush --markdown``).

The comment starts with a hidden marker so each push finds and edits the same comment instead of adding one, then
(from ``code-intel pr``) a hidden state line the next push compares against (:mod:`code_intel.pr.since`).
Locations link to the head commit when the repository and sha are known. The body stays under GitHub's 65,536
character limit: lists are cut at a display limit and the details section is the first thing dropped.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from code_intel.mcp.formatting import format_places, notes_of, users_of_values, with_values
from code_intel.mcp.tools.impact import tier_limits

MARKER = "<!-- code-intel:pr-report -->"
GITHUB_LIMIT = 65_000
TIER_LABEL = {
    "will_break": "will break",
    "may_not_fit": "may not fit",
    "uses_it": "use it directly",
    "likely_affected": "likely affected",
    "may_need_testing": "may need testing",
}
TIER_ICON = {"will_break": "🔴", "may_not_fit": "🟠", "uses_it": "⚪", "likely_affected": "🟡", "may_need_testing": "🔵"}


def _cell(text: Any) -> str:
    return str("" if text is None else text).replace("|", "\\|").replace("\n", " ")


def _label(sym: dict[str, Any]) -> str:
    nid = sym.get("id") or ""
    parts = nid.rsplit(":", 2)
    if len(parts) == 3 and parts[2] in ("Method", "Function", "Class") and parts[1]:
        return parts[1]
    return sym.get("name") or nid


class _Links:
    def __init__(self, repo: str | None, sha: str | None, server: str = "https://github.com") -> None:
        self.base = f"{server.rstrip('/')}/{repo}/blob/{sha}/" if repo and sha else ""

    def loc(self, file_path: str | None, line: int | None = None, at: str = "") -> str:
        """A place as a link; *at*: the text of its line, where it names more of them."""
        fp = file_path or ""
        text = f"{fp}:{at or line}" if line else fp
        if not self.base or not fp:
            return f"`{text}`"
        return f"[`{text}`]({self.base}{fp}" + (f"#L{line}" if line else "") + ")"


def _table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]
    return out


def _n(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _more(n: int, what: str = "more") -> list[str]:
    return ["", f"<sub>…and {n} {what} (run `code-intel diff-impact --json` for everything)</sub>"] if n > 0 else []


def render_markdown(
    report: dict[str, Any],
    *,
    repo: str | None = None,
    head_sha: str | None = None,
    server_url: str = "https://github.com",
    title: str = "code-intel: what this pull request can break",
    footer: str = "",
    limit: int = 15,
    details: bool = True,
    state: str = "",
    since: str | None = None,
) -> str:
    """The sticky comment body for one diff report. *state*: the hidden line for the next push; *since*: the line
    saying what moved since the last report (both from :mod:`code_intel.pr.since`)."""
    top = [MARKER, *([state] if state else []), f"### {title}", "", *([since, ""] if since else [])]
    body = _render(report, _Links(repo, head_sha, server_url), top, footer, limit, details)
    if len(body) > GITHUB_LIMIT and details:
        body = _render(report, _Links(repo, head_sha, server_url), top, footer, limit, False)
    if len(body) > GITHUB_LIMIT:
        body = body[: GITHUB_LIMIT - 200] + "\n\n…(truncated: GitHub's comment size limit)\n"
    return body


def _render(r: dict[str, Any], links: _Links, top: list[str], footer: str, limit: int, details: bool) -> str:
    from code_intel.pr.comment_evidence import joined_evidence

    r = joined_evidence(r, limit)
    lines = list(top)
    if r.get("notes"):
        lines += [*(f"> {note}" for note in r["notes"]), ""]
    if r["changed"] or r.get("removed") or r.get("fields"):
        for section in _SECTIONS:
            lines += section(r, links, limit)
        if details and r["counts"]["affected"]:
            lines += _every_dependent(r, links)
    else:
        lines += [
            (f"No changed functions, methods or classes found in the graph for this diff ({r['counts']['files']} files changed)."),
            "",
        ]
        if r["tests"]:
            lines += _tests(r, links, limit)
    if footer:
        lines.append(f"<sub>{footer}</sub>")
    return "\n".join(lines) + "\n"


def _list(intro: list[str], headers: list[str], rows: list[list[Any]], hidden: int) -> list[str]:
    """A section's heading and intro, its table, a "…and N more" line when rows were cut, then a blank line."""
    return [*intro, *_table(headers, rows), *_more(hidden), ""]


# the warnings under the headline that need a look first: count key, text
_FLAGS = (
    ("removed_referenced", "⚠️ {} removed symbol(s) still referenced"),
    ("new_dead", "🪦 {} new dead symbol(s)"),
    ("untested_hubs", "🕸️ {} hub(s) changed with no test reaching them"),
)


def _headline(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    c = r["counts"]
    tiers = " · ".join(f"{TIER_ICON[k]} {c[k]} {TIER_LABEL[k]}" for k in TIER_LABEL)
    changed = with_values(_n(c["changed"], "changed symbol"), r.get("fields") or [])
    used = users_of_values(r.get("fields") or [])
    lines = [
        f"**{changed}** in {_n(c['files'], 'file')} → **{_n(c['affected'], 'dependent')}** "
        f"({tiers}) · **{_n(c['outside_callers'], 'caller')} outside the diff**{f' · **{used}**' if used else ''}"
    ]
    flags = [text.format(c[key]) for key, text in _FLAGS if c.get(key)]
    if flags:
        lines += ["", " · ".join(flags)]
    return [*lines, ""]


def _checks(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    # graph checks first: they say what will fail; the sections below say who depends on what changed
    from code_intel.review.findings import markdown_lines

    return markdown_lines(r, links.loc, limit)


def _removed(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    # a removed definition the checks already report (with exact lines) is not listed twice
    removed = [x for x in r.get("removed", []) if x["referenced_by"]]
    if not removed:
        return []
    rows = [
        [f"`{x['name']}`", f"`{x['file_path']}:{x['old_line']}` (old)", _still_named_in(x["referenced_by"], links)] for x in removed[:limit]
    ]
    return _list(["#### ⚠️ Removed, but still referenced", ""], ["symbol", "was defined", "still named in"], rows, len(removed) - limit)


def _unclear(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    unclear = [x for x in r.get("removed", []) if x.get("unclear")]
    if not unclear:
        return []
    uses = sum(len(ref["lines"]) for x in unclear for ref in x["unclear"])
    rows = [[f"`{x['name']}`", f"`{x['file_path']}:{x['old_line']}` (old)", _still_named_in(x["unclear"], links)] for x in unclear[:limit]]
    intro = [f"#### Unclear uses of removed names ({uses})", "", "The code does not say whether these are the removed ones:", ""]
    return _list(intro, ["name", "was defined", "used in"], rows, len(unclear) - limit)


def _rebound(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    rebound = [x for x in r.get("removed", []) if x.get("rebound")]
    if not rebound:
        return []
    rows = [[f"`{x['name']}`", f"`{x['file_path']}:{x['old_line']}` (old)", _still_named_in(x["rebound"], links)] for x in rebound[:limit]]
    intro = ["#### Removed, and another definition answers now", ""]
    return _list(intro, ["name", "was defined", "used in"], rows, len(rebound) - limit)


def _still_named_in(refs: list[dict[str, Any]], links: _Links) -> str:
    """The first three files that still name a removed symbol, with the lines, then how many more."""
    shown = "; ".join(
        links.loc(ref["file_path"], ref["lines"][0] if ref["lines"] else None, format_places([[line] for line in ref["lines"]])) + ref.get("where", "")
        for ref in refs[:3]
    )
    return shown + (f" +{len(refs) - 3}" if len(refs) > 3 else "")


def _outside_callers(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    oc = r["outside_callers"]
    hidden = r.get("comment_outside_hidden", len(oc) - limit)
    if not oc and not hidden:
        return []
    why = any(x["why"] for x in oc[:limit])
    rows = [
        [
            f"`{_label(x)}`",
            links.loc(x["file_path"], x["start_line"]),
            x.get("comment_places") or format_places(x.get("called_at", [])),
            f"{TIER_ICON[x['tier']]} {TIER_LABEL[x['tier']] if x['tier'] != 'uses_it' else 'may behave differently'}",
            *([x["why"]] if why else []),
            ", ".join(f"`{n}`" for n in x["reaches"][:3]),
            x.get("via", ""),
        ]
        for x in oc[:limit]
    ]
    intro = ["#### Callers outside the diff", "", "Code that depends on what changed but that this pull request does not touch:", ""]
    return _list(intro, ["caller", "where", "at", "tier", *(["why"] if why else []), "depends on", "via"], rows, hidden)


def _changed_fields(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    fields = [x for x in r.get("fields") or [] if x["class"]]  # who reads a constant is no problem by itself: ``diff-impact`` has them
    if not fields:
        return []
    kinds = ("set_at", "read_at", "named_at")
    rows = [
        [
            f"`{x['class']}.{x['name']}`",
            x["change"],
            *("not known" if x[kind] is None else _still_named_in(x[kind], links) for kind in kinds),
        ]
        for x in fields[:limit]
    ]
    intro = ["#### Changed fields", "", "Who sets and reads one, by the graph, and where else code has the name, which proves nothing:", ""]
    return _list(intro, ["field", "change", "set in", "read in", "only named in"], rows, len(fields) - limit)


def _changed_symbols(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    if not r["changed"]:
        return []
    changed = sorted(r["changed"], key=lambda s: (-(s.get("callers") or 0), s["file_path"], s["start_line"] or 0))
    rows = [
        [f"`{_label(s)}`", s["kind"], links.loc(s["file_path"], s["start_line"]), s["change"], s.get("callers", 0)] for s in changed[:limit]
    ]
    return _list(["#### Changed symbols", ""], ["symbol", "kind", "where", "change", "callers"], rows, len(changed) - limit)


def _dead_code(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    dead = r["dead_code"]
    if not dead:
        return []
    rows = [[f"`{_label(x)}`", links.loc(x["file_path"], x["start_line"]), "new" if x["new"] else "existing"] for x in dead[:limit]]
    intro = ["#### Dead code in this diff", "", "No caller, import or reference reaches these in the graph:", ""]
    return _list(intro, ["symbol", "where", "status"], rows, len(dead) - limit)


def _hubs(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    hubs = r["hubs"]
    if not hubs:
        return []
    rows = [
        [
            f"`{_label(x)}`",
            links.loc(x["file_path"], x["start_line"]),
            x["callers"],
            "⚠️ none" if x["untested"] else ", ".join(f"`{t}`" for t in x["tests"][:3]),
        ]
        for x in hubs[:limit]
    ]
    return _list(["#### Hubs touched", ""], ["symbol", "where", "callers", "tests that reach it"], rows, len(hubs) - limit)


def _tests(r: dict[str, Any], links: _Links, limit: int) -> list[str]:
    tests = r["tests"]
    if not tests:
        return ["#### Suggested tests", "", "No test has a direct path to the changed symbols.", ""]
    run, by_hand, left_out = (r["test_commands"][key] for key in ("run", "by_hand", "left_out"))
    notes = notes_of(dict.fromkeys(run, "") | r["test_commands"]["notes"])
    lines = ["#### Suggested tests", "", *(["```bash", *run, "```"] if run else []), *(line for note in notes for line in ("", note))]
    if by_hand:  # no runner of this language is known
        lines += [*([""] if run else []), f"Test files to run by hand: {', '.join(f'`{path}`' for path in by_hand)}"]
    return [*lines, *_more(left_out, "more test files"), ""]


# the comment's sections, in order (the details block is added after them when asked for and there is room)
_SECTIONS: tuple[Callable[[dict[str, Any], _Links, int], list[str]], ...] = (
    _headline,
    _checks,
    _removed,
    _rebound,
    _unclear,
    _outside_callers,
    _changed_fields,
    _changed_symbols,
    _dead_code,
    _hubs,
    _tests,
)


def _every_dependent(r: dict[str, Any], links: _Links) -> list[str]:
    """Every dependent by tier, 50 a tier or more (``tier_limits``): the details block, the first thing dropped when the comment is too long."""
    lines = ["<details><summary>Every dependent, by tier</summary>", ""]
    limits = tier_limits(50, sum(len(r["tiers"][tier]) for tier in ("will_break", "may_not_fit", "uses_it")))
    for (key, tier_label), most in zip(TIER_LABEL.items(), limits, strict=True):
        tier = r["tiers"][key]
        if tier:
            rows = [
                [
                    f"`{_label(x)}`",
                    links.loc(x["file_path"], x["start_line"]),
                    x["depth"],
                    f"{x['confidence']:.2f}",
                    ", ".join(f"`{n}`" for n in x["reaches"][:2]),
                ]
                for x in tier[:most]
            ]
            lines += _list(
                [f"**{TIER_ICON[key]} {tier_label} ({len(tier)})**", ""],
                ["symbol", "where", "depth", "confidence", "via changed"],
                rows,
                len(tier) - most,
            )
    return [*lines, "</details>", ""]
