"""The diff report as GitHub-flavoured markdown: the sticky pull-request comment (and ``code-intel prepush --markdown``).

The comment starts with a hidden marker so each push finds and edits the same comment instead of adding one, then
(from ``code-intel pr``) a hidden state line the next push compares against (:mod:`code_intel.pr.since`).
Locations link to the head commit when the repository and sha are known. The body stays under GitHub's 65,536
character limit: lists are cut at a display limit and the details section is the first thing dropped.
"""

from __future__ import annotations

from typing import Any

MARKER = "<!-- code-intel:pr-report -->"
GITHUB_LIMIT = 65_000
TIER_LABEL = {"will_break": "will break", "likely_affected": "likely affected", "may_need_testing": "may need testing"}
TIER_ICON = {"will_break": "🔴", "likely_affected": "🟡", "may_need_testing": "🔵"}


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

    def loc(self, file_path: str | None, line: int | None = None) -> str:
        fp = file_path or ""
        text = f"{fp}:{line}" if line else fp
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
    c = r["counts"]
    lines: list[str] = list(top)
    if not r["changed"] and not r.get("removed"):
        lines += [("No changed functions, methods or classes found in the graph for this diff "
                   f"({c['files']} files changed)."), ""]
        if footer:
            lines += [f"<sub>{footer}</sub>"]
        return "\n".join(lines) + "\n"

    tiers = " · ".join(f"{TIER_ICON[k]} {c[k]} {TIER_LABEL[k]}" for k in TIER_LABEL)
    lines.append(f"**{_n(c['changed'], 'changed symbol')}** in {_n(c['files'], 'file')} → **{_n(c['affected'], 'dependent')}** "
                 f"({tiers}) · **{_n(c['outside_callers'], 'caller')} outside the diff**")
    flags = []
    if c.get("removed_referenced"):
        flags.append(f"⚠️ {c['removed_referenced']} removed symbol(s) still referenced")
    if c.get("new_dead"):
        flags.append(f"🪦 {c['new_dead']} new dead symbol(s)")
    if c.get("untested_hubs"):
        flags.append(f"🕸️ {c['untested_hubs']} hub(s) changed with no test reaching them")
    if r.get("capped"):
        flags.append(f"traversed the {r['traversed']} most-called changed symbols")
    if flags:
        lines += ["", " · ".join(flags)]
    lines.append("")

    # graph checks first: they say what will fail; the sections below say who depends on what changed
    from code_intel.review.findings import markdown_lines

    lines += markdown_lines(r, links.loc, limit)
    # a removed definition the checks already report (with exact lines) is not listed twice
    removed = [x for x in r.get("removed", []) if x["referenced_by"] and not x.get("covered_by_checks")]
    if removed:
        lines += ["#### ⚠️ Removed, but still referenced", ""]
        rows = [[f"`{x['name']}`", f"`{x['file_path']}:{x['old_line']}` (old)",
                 ", ".join(links.loc(ref["file_path"], ref["lines"][0] if ref["lines"] else None)
                           for ref in x["referenced_by"][:3]) + (f" +{len(x['referenced_by']) - 3}" if len(x["referenced_by"]) > 3 else "")]
                for x in removed[:limit]]
        lines += _table(["symbol", "was defined", "still named in"], rows) + _more(len(removed) - limit) + [""]

    oc = r["outside_callers"]
    if oc:
        lines += ["#### Callers outside the diff", "",
                  "Code that depends on what changed but that this pull request does not touch:", ""]
        rows = [[f"`{_label(x)}`", links.loc(x["file_path"], x["start_line"]), f"{TIER_ICON[x['tier']]} {TIER_LABEL[x['tier']]}",
                 ", ".join(f"`{n}`" for n in x["reaches"][:3]), x.get("via", "")]
                for x in oc[:limit]]
        lines += _table(["caller", "where", "tier", "depends on", "via"], rows) + _more(len(oc) - limit) + [""]

    changed = sorted(r["changed"], key=lambda s: (-(s.get("callers") or 0), s["file_path"], s["start_line"] or 0))
    lines += ["#### Changed symbols", ""]
    rows = [[f"`{_label(s)}`", s["kind"], links.loc(s["file_path"], s["start_line"]), s["change"], s.get("callers", 0)]
            for s in changed[:limit]]
    lines += _table(["symbol", "kind", "where", "change", "callers"], rows) + _more(len(changed) - limit) + [""]

    if r["dead_code"]:
        lines += ["#### Dead code in this diff", "",
                  "No caller, import or reference reaches these in the graph:", ""]
        rows = [[f"`{_label(x)}`", links.loc(x["file_path"], x["start_line"]), "new" if x["new"] else "existing"]
                for x in r["dead_code"][:limit]]
        lines += _table(["symbol", "where", "status"], rows) + _more(len(r["dead_code"]) - limit) + [""]

    if r["hubs"]:
        lines += ["#### Hubs touched", ""]
        rows = [[f"`{_label(x)}`", links.loc(x["file_path"], x["start_line"]), x["callers"],
                 "⚠️ none" if x["untested"] else ", ".join(f"`{t}`" for t in x["tests"][:3])]
                for x in r["hubs"][:limit]]
        lines += [*_table(["symbol", "where", "callers", "tests that reach it"], rows), ""]

    lines += ["#### Suggested tests", ""]
    if r["tests"]:
        shown = r["tests"][:25]
        lines += ["```bash", "python -m pytest " + " ".join(shown), "```", *_more(len(r["tests"]) - len(shown), "more test files")]
    else:
        lines.append("No test has a direct path to the changed symbols.")
    lines.append("")

    if details and c["affected"]:
        lines += ["<details><summary>Every dependent, by tier</summary>", ""]
        for key, tier_label in TIER_LABEL.items():
            rows_all = r["tiers"][key]
            if not rows_all:
                continue
            lines += [f"**{TIER_ICON[key]} {tier_label} ({len(rows_all)})**", ""]
            rows = [[f"`{_label(x)}`", links.loc(x["file_path"], x["start_line"]), x["depth"],
                     f"{x['confidence']:.2f}", ", ".join(f"`{n}`" for n in x["reaches"][:2])] for x in rows_all[:50]]
            lines += _table(["symbol", "where", "depth", "confidence", "via changed"], rows) + _more(len(rows_all) - 50) + [""]
        lines += ["</details>", ""]

    if footer:
        lines.append(f"<sub>{footer}</sub>")
    return "\n".join(lines) + "\n"
