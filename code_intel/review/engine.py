"""Review a diff with the code graph: ``review(repo, "main...HEAD")`` → a ranked, de-duplicated :class:`Report`.

Steps: resolve the range → build the base and head graph snapshots (cached by tree) → ``git diff -U0`` →
deterministic checks (:mod:`code_intel.review.checks`) → merge findings about the same symbol → rank.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import Any

from code_intel.gitref import default_branches, target_branch
from code_intel.qa.history import attach_fix_tests, check_undoes_recent_fix, cut_history_note, recent_fix_findings
from code_intel.review.checks import (
    ALL_CHECKS,
    Context,
    build_context,
    changed_symbols,
    is_test_path,
    missing_tags_note,
    run_checks,
)
from code_intel.review.config_keys import check_config_keys
from code_intel.review.contract_changes import check_contracts
from code_intel.review.contracts import check_unchecked_none
from code_intel.review.coverage import READ_BY_A_MODEL, UNREAD, before_build, coverage, empty_range
from code_intel.review.describe import Description, check_description
from code_intel.review.drift import check_design_drift
from code_intel.review.exception_flow import check_exception_flow
from code_intel.review.facts import Fact, changed_symbol_facts, in_symbol
from code_intel.review.fields import check_field_contracts
from code_intel.review.fix_history import check_readds_fixed_code
from code_intel.review.issues import text_only
from code_intel.review.latency import together
from code_intel.review.linemap import Diff, git_diff
from code_intel.review.model import SEVERITIES, ChangedSymbol, Evidence, Finding, Report
from code_intel.review.read_write_race import check_read_write_race
from code_intel.review.required_fields import check_required_fields
from code_intel.review.resident import PreparedSide, index_for
from code_intel.review.rulepacks import check_framework_rules
from code_intel.review.snapshot import (
    WORKTREE,
    Snapshot,
    SnapshotBuilder,
    git,
    resolve_ref,
    working_files,
)
from code_intel.review.sources import read_blob, read_listed
from pipeline.scan import LINKED, leads_out, some

_SEV_RANK = {s: i for i, s in enumerate(reversed(SEVERITIES))}  # info 0, warning 1, error 2
HISTORY_CHECKS = (check_undoes_recent_fix, check_readds_fixed_code)
DEFAULT_CHECKS = (
    *ALL_CHECKS,
    check_contracts,
    check_field_contracts,
    check_required_fields,
    check_exception_flow,
    check_read_write_race,  # check-then-write races: a guard or read, then a write that does not re-check it
    check_design_drift,  # design notes: the practice a changed function's siblings share
    check_unchecked_none,
    check_framework_rules,
    *HISTORY_CHECKS,
    check_config_keys,  # Also reads config files and documentation in the head tree.
)


#: For the JSON of a review that has no list of what the checks found.
NOT_EXAMINED = "code-intel's own checks did not run, or not to their end, so what they would find is not in here: --no-model runs them alone"


def parse_range(repo: Path, spec: str | None) -> tuple[str, str]:
    """(base ref, head ref) of a range spec.

    ``A..B`` → A, B. ``A...B`` → merge-base(A, B), B (what a PR shows). ``A`` → A vs the working tree.
    None → HEAD vs the working tree (uncommitted changes; a review takes :func:`own_work`).
    """
    if not spec:
        return "HEAD", WORKTREE
    if spec.startswith("-"):
        raise ValueError(f"refusing range that looks like an option: {spec!r}")
    if "..." in spec:
        a, b = spec.split("...", 1)
        a, b = a or "HEAD", b or "HEAD"
        mb = str(git(repo, "merge-base", "--end-of-options", resolve_ref(repo, a), resolve_ref(repo, b))).strip()
        return mb, b
    if ".." in spec:
        a, b = spec.split("..", 1)
        return a or "HEAD", b or "HEAD"
    return spec, WORKTREE


def own_work(repo: Path, target: str | None = None) -> tuple[str, str, str]:
    """What a review without a range compares, and how it is called: all that a pull request of this branch would hold.
    That is its commits since it left *target* (default: the branch that git knows it goes to) and the work that is not
    committed. Where git knows no such branch, or the two share no commit, only the work that is not committed. A default
    branch with another number of commits since is named too: git does not tell a branch below this one from this one's own
    pushed copy, nor to which of several remotes it goes."""
    target = target or target_branch(repo)
    left = str(git(repo, "merge-base", "HEAD", resolve_ref(repo, target), check=False)).strip() if target else ""
    if not target or not left:
        why = f"no commit in common with {target}" if target else "git knows no branch this one goes to: `code-intel review --base BRANCH` names it"
        return "HEAD", WORKTREE, f"uncommitted work against HEAD ({why})"

    def commits(since: str) -> str:
        count = str(git(repo, "rev-list", "--count", f"{since}..HEAD")).strip()
        return f"{count} commit{'' if count == '1' else 's'}"

    ours = commits(target)
    said = f"what this branch adds to {target}: {ours} and any uncommitted work"
    if left != resolve_ref(repo, "HEAD"):
        said += " (that work alone: code-intel review HEAD)"
    others = [other for other in default_branches(repo) if commits(other) != ours]
    for other in others:
        said += f". The whole branch against {other}: {commits(other)}; --base {other}"
    if others:
        said += ", or --pr NUMBER, which asks GitHub"
    return left, WORKTREE, said


def _merge(findings: list[Finding]) -> list[Finding]:
    """One finding per (rule, symbol); a public-API note folds into an error about the same symbol."""
    by_key: dict[tuple[str, str], Finding] = {}
    order: list[tuple[str, str]] = []
    for f in findings:
        key = (f.rule, f.symbol or f"{f.path}:{f.line}")
        if key in by_key:
            g = by_key[key]
            def at(e: Evidence) -> tuple[str, int | None, str, int | None, str]:
                return e.path, e.occurrence_line or e.line, e.side, e.column, e.member

            seen = {at(e) for e in g.evidence}
            g.evidence.extend(e for e in f.evidence if at(e) not in seen)
            seen = {at(e) for e in g.evidence}
            g.more = list({at(e): e for e in (*f.more, *g.more) if at(e) not in seen}.values())
            g.confidence = max(g.confidence, f.confidence)
            if _SEV_RANK[f.severity] > _SEV_RANK[g.severity]:
                g.severity = f.severity
            continue
        by_key[key] = f
        order.append(key)
    out = [by_key[k] for k in order]
    errors = {f.symbol: f for f in out if f.severity == "error" and f.symbol}
    kept: list[Finding] = []
    for f in out:
        host = errors.get(f.symbol)
        if f.rule == "public-api-break" and host is not None and host is not f:
            host.tags = sorted(set(host.tags) | {"public-api", *f.tags})
            host.message += f" It is also public API: {f.title.split(' was ', 1)[-1] if ' was ' in f.title else f.title}."
            continue
        kept.append(f)
    return kept


def review(
    repo: Path,
    spec: str | None = None,
    *,
    base: str | None = None,
    head: str | None = None,
    target: str | None = None,
    compared: str = "",
    cache_dir: Path | None = None,
    checks=DEFAULT_CHECKS,
    log: Callable[[str], None] = lambda _m: None,
    graphs: bool = True,
    suggest_repeats: bool = False,
    note: Callable[[str], None] = lambda _m: None,
    ready: str | Path | None = None,
) -> Report:
    """Review the change *spec* (or *base* → *head*, called *compared*; with neither, :func:`own_work` against *target*) of
    the git repository at *repo*. ``graphs=False`` stops after the diff: no graph, no checks (the plain-model control of an
    evaluation). *note* hears, before any graph is built, what a review without a range compares, and each changed file
    the graphs will lack (:func:`code_intel.review.coverage.before_build`). *ready*: the database of a graph that the
    caller has, which may be that of the head."""
    repo = repo.resolve()
    t0 = time.perf_counter()
    if base is None or head is None:
        base, head, compared = (*parse_range(repo, spec), "") if spec else own_work(repo, target)
    if compared:
        note(f"reviewing {compared}")  # before a graph is built or a model is paid
    base_sha = resolve_ref(repo, base)
    head_sha = WORKTREE if head == WORKTREE else resolve_ref(repo, head)
    timings: dict[str, float] = {}
    with SnapshotBuilder(repo, cache_dir=cache_dir, log=log, ready=Path(ready) if ready is not None else None) as sb:
        t = time.perf_counter()
        diff: Diff = git_diff(repo, base_sha, head_sha)
        timings["diff_s"] = round(time.perf_counter() - t, 3)
        report = Report(base, head, base_sha, head_sha, compared=compared)
        report.files = _files(diff)
        if not diff.files:
            report.notes.append("no changes in range")
            if head_sha != WORKTREE:  # a clean working tree is a normal state; an explicit empty range is not
                report.problems.append(empty_range(spec or f"{base}..{head}"))
            report.stats = {"timings": timings, "elapsed_s": round(time.perf_counter() - t0, 3)}
            return report
        if not graphs:
            report.is_examined, report.not_seen = False, [NOT_EXAMINED]
            report.stats = {"timings": timings, "elapsed_s": round(time.perf_counter() - t0, 3)}
            return report
        files = working_files(repo) if head_sha == WORKTREE else frozenset()
        for line in before_build(diff, lambda side, path: _blob(repo, base_sha if side == "base" else head_sha, path, files)):
            note(line)
        t = time.perf_counter()
        bsnap, hsnap, built = sb.pair(base_sha, head_sha)
        timings |= built | {"graphs_s": round(time.perf_counter() - t, 3)}  # graphs_s: both sides, built at once
        review_snapshots(bsnap, hsnap, diff, checks=checks, report=report, timings=timings)
        if suggest_repeats and report.context is not None:
            from code_intel.review.already_there import candidates
            from code_intel.review.start import tried

            report.repeated_code = tried(report.notes, lambda: candidates(report.context), [])
        report.stats["elapsed_s"] = round(time.perf_counter() - t0, 3)
    return report


def _blob(repo: Path, sha: str, path: str, files: Collection[str]) -> bytes | None:
    """*path*'s bytes at *sha* (for the working tree, on disk and only one of *files*); None when it has none there."""
    if sha == WORKTREE:
        return read_listed(repo, path, files)
    return read_blob(repo, sha, path) or None


def review_snapshots(
    bsnap: Snapshot | PreparedSide,
    hsnap: Snapshot | PreparedSide,
    diff: Diff,
    *,
    checks=DEFAULT_CHECKS,
    report: Report | None = None,
    timings: dict[str, float] | None = None,
) -> Report:
    """Run the checks on two built snapshots and their diff (the engine without git: evaluations call this)."""
    t = time.perf_counter()
    bix, hix = index_for(bsnap, diff.base), index_for(hsnap, diff.head)
    bsnap, hsnap = bix.snap, hix.snap
    report = report or Report(bsnap.ref, hsnap.ref, bsnap.sha, hsnap.sha)
    timings = timings if timings is not None else {}
    if not report.files:
        report.files = _files(diff)
    parsed = coverage(diff, bix, hix)
    ctx = build_context(bix, hix, diff, parsed)
    report.context = ctx
    selected = _examine(report, checks)
    timings["checks_s"] = round(time.perf_counter() - t, 3)
    report.stats = _stats(bsnap, hsnap, ctx, report, timings, tests_selected=selected)
    report.stats["not_in_graph"] = parsed.files
    if names := _not_on_this_disk(ctx):
        report.stats["not_on_this_disk"] = names
    if outside := _behind_a_link(ctx):
        report.stats["not_read"] = outside
    report.not_in_graph += parsed.not_in_graph
    return report


def _examine(report: Report, checks=DEFAULT_CHECKS) -> int:
    """What the checks and the graph say of the change: findings, changed symbols, tests, units and facts, and as notes what the checks could not
    see, from the report's context into the *report*. How many tests the selection finds."""
    ctx = report.context
    findings = _default_findings(ctx) if checks is DEFAULT_CHECKS and ctx.base.repo is not None else run_checks(ctx, checks)
    report.findings = _merge(findings)
    report.changed = changed_symbols(ctx)
    selected = _tests_to_run(ctx, report.changed)
    report.tests_to_run = selected[:40]
    report.units = units(ctx, report)
    report.facts = changed_symbol_facts(ctx, report.changed, report.findings)
    inside, inside_findings = in_symbol(ctx)  # facts about the changed code itself (body_facts)
    report.facts += inside
    if checks is DEFAULT_CHECKS:  # flags with the default checks; a caller that names its checks gets just those
        report.findings = _merge([*report.findings, *inside_findings])
    report.notes += _not_seen(ctx, checks)
    return len(selected)


def _not_seen(ctx: Context, checks) -> list[str]:
    """What the checks could not see of the change, a note for each cause: a list of findings says nothing of that, also an empty one."""
    names, outside = _not_on_this_disk(ctx), _behind_a_link(ctx)
    notes = (
        *ctx.parsed.notes,
        *ctx.ignored_use_notes(),
        cut_history_note(ctx) if check_undoes_recent_fix in checks else "",
        missing_tags_note(ctx),
        "signature checks cover Python and Go; removed-symbol and dead-code checks cover every indexed language" if _has_non_python_code(ctx) else "",
        f"not in the graph, this disk cannot hold their names: {some(names, '--format json')}" if names else "",
        f"not read, {LINKED}: {some(outside, '--format json')}" if outside else "",
    )
    return [note for note in notes if note]


def _not_on_this_disk(ctx: Context) -> list[str]:
    return [name.encode(errors="surrogateescape").decode(errors="backslashreplace") for name in sorted({*ctx.base.refused, *ctx.head.refused})]


def _behind_a_link(ctx: Context) -> list[str]:
    """The changed files that are not committed and that a link leads to, out of the repository."""
    return leads_out(ctx.base.repo, sorted(ctx.diff.changed_paths())) if ctx.head.sha == WORKTREE and ctx.base.repo is not None else []


def examined(report: Report, description: Description | None = None, rules_off: Collection[str] = ()) -> dict[str, Any]:
    """What the JSON of every review says of the change in the *report*'s context, but for the findings of *rules_off*, for a report that has none (:func:`with_the_checks`).
    *description*: the author's words, which are checked against it."""
    own = Report(report.base, report.head, report.base_sha, report.head_sha, not_in_graph=report.not_in_graph, context=report.context)
    own.files = _files(own.context.diff)
    selected = _examine(own)
    own.findings = [found for found in own.findings if found.rule not in rules_off]
    if description is not None:
        own.findings = _merge(own.findings + check_description(own, description, repo=report.context.base.repo))
    rows = [found.to_dict() | {"confidence": found.confidence} for found in own.ranked()]  # not rounded: they are ranked again
    notes = [note.replace(UNREAD, READ_BY_A_MODEL) for note in (*text_only(own), *own.notes)]
    return {"tests_selected": selected, "not_seen": notes, **own.examined(), "findings": rows}


def with_the_checks(report: Report) -> Report:
    """The report as the JSON has it: with what was :func:`examined` beside a model, here or by another process. The text for people is made without that: it shows
    the issues of the model."""
    said = report.beside
    if said is None or "findings" not in said:  # none, or a check ended with an error
        return report if said is None else replace(report, not_seen=[*report.not_seen, *said["not_seen"]])
    changed, facts = [ChangedSymbol(**row) for row in said["changed_symbols"]], [Fact(**row) for row in said["facts"]]
    same = {key: said[key] for key in ("tests_to_run", "units", "not_in_graph")}
    whole = replace(report, findings=[Finding.from_dict(row) for row in said["findings"]], changed=changed, facts=facts, **same, notes=[*report.notes],
                    not_seen=[*said["not_seen"]], stats=report.stats | {"tests_selected": said["tests_selected"]}, is_examined=True)
    whole = filter_report(whole, *report.limits)
    if whole.findings_cut:
        whole.not_seen.append(f"{whole.findings_cut} lower-ranked finding(s) not shown (--max-findings {report.limits[1]})")
    return whole


def _default_findings(ctx: Context) -> list[Finding]:
    """Overlap git reads with independent checks. Reassemble by rule order before deduplication."""
    # The history worker reads the base through its own line cache. Graph indexes remain shared.
    reader = replace(ctx, base=replace(ctx.base, _lines=ctx.base._lines.copy()))

    def history() -> dict[int, list[Finding]]:
        return {i: recent_fix_findings(reader) if check is check_undoes_recent_fix else check(reader)
                for i, check in enumerate(DEFAULT_CHECKS) if check in HISTORY_CHECKS}

    def local() -> dict[int, list[Finding]]:
        return {i: check(ctx) for i, check in enumerate(DEFAULT_CHECKS) if check not in HISTORY_CHECKS}

    findings, past = together(local, history)
    findings.update(past)
    attach_fix_tests(ctx, findings[DEFAULT_CHECKS.index(check_undoes_recent_fix)])
    return [finding for i in range(len(DEFAULT_CHECKS)) for finding in findings[i]]


def _tests_to_run(ctx: Context, changed: list[ChangedSymbol]) -> list[str]:
    """Every changed symbol's selected tests, each at its best rank across symbols (call paths first, then paths
    through an object, then names), so the first ids are the closest tests of the whole change."""
    best: dict[str, tuple] = {}
    for c in changed:
        ix = ctx.bix if c.change in ("removed", "moved", "renamed") else ctx.hix
        for h in ix.selected_tests(c.id):
            key = (*h.rank(), h.node_id)
            best[h.node_id] = min(key, best.get(h.node_id, key))
    return [tid for tid, _ in sorted(best.items(), key=lambda kv: kv[1])]


def _stats(bsnap: Snapshot, hsnap: Snapshot, ctx: Context, report: Report, timings: dict[str, float],
           tests_selected: int) -> dict:
    return {
        "timings": timings,
        "base_graph": {"nodes": bsnap.graph.node_count, "edges": bsnap.graph.edge_count},
        "head_graph": {"nodes": hsnap.graph.node_count, "edges": hsnap.graph.edge_count},
        "hub_threshold": ctx.hub_min,
        "symbols": {"added": len(ctx.added_ids), "removed": len(ctx.removed_ids),
                    "modified": len(ctx.modified_ids), "moved": len(ctx.moved), "renamed": len(ctx.renamed)},
        "test_files_changed": sum(1 for f in report.files if is_test_path(f["path"])),
        "tests_selected": tests_selected,  # tests_to_run lists the first 40
    }


def _has_non_python_code(ctx: Context) -> bool:
    endings = (".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte", ".go")
    paths = [f.new_path or f.old_path or "" for f in ctx.diff.files]
    return any(path.endswith(endings) or "typescript" in (ctx.head.language(path), ctx.base.language(path)) for path in paths)


UNIT_MAX_LINES = 300


def units(ctx, report: Report) -> list[dict]:
    """Review units: changed (non-test) symbols linked by CALLS on either side, plus the symbols of one file, as
    connected components; a component over ``UNIT_MAX_LINES`` changed lines is split by file."""
    syms = [c for c in report.changed if not is_test_path(c.path)]
    ids = {c.id for c in syms}
    parent = {i: i for i in ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for ix in (ctx.bix, ctx.hix):
        for sid in ids:
            for e in ix.callers(sid):
                if e.source_id in ids:
                    union(sid, e.source_id)
    by_file: dict[str, str] = {}
    for c in syms:
        if c.path in by_file:
            union(c.id, by_file[c.path])
        by_file.setdefault(c.path, c.id)
    lines_of: dict[str, int] = {}
    for c in syms:
        node = (ctx.hix.symbols.get(c.id) or ctx.bix.symbols.get(c.id))
        a, b = (node.start_line or 0), (node.end_line or node.start_line or 0)
        added = ctx.added_by_file.get(c.path, set())
        removed = ctx.removed_by_file.get(c.path, set())
        lines_of[c.id] = sum(1 for ln in added if a <= ln <= b) + sum(1 for ln in removed if a <= ln <= b)
    groups: dict[str, list] = {}
    for c in syms:
        groups.setdefault(find(c.id), []).append(c)
    out: list[dict] = []
    for members in sorted(groups.values(), key=lambda g: (-len(g), g[0].path)):
        chunks = [members]
        if sum(min(lines_of[m.id], 10**6) for m in members) > UNIT_MAX_LINES and len({m.path for m in members}) > 1:
            per: dict[str, list] = {}
            for m in members:
                per.setdefault(m.path, []).append(m)
            chunks = list(per.values())
        for chunk in chunks:
            out.append({"id": f"u{len(out) + 1}", "symbols": [m.id for m in chunk],
                        "files": sorted({m.path for m in chunk}),
                        "changed_lines": min(sum(lines_of[m.id] for m in chunk), 10**6)})
    return out


def _files(diff: Diff) -> list[dict]:
    return [{"path": f.new_path or f.old_path, "old_path": f.old_path, "status": f.status,
             "added": sum(len(h.added) for h in f.hunks), "removed": sum(len(h.removed) for h in f.hunks)}
            for f in diff.files]


def filter_report(report: Report, min_severity: str = "info", max_findings: int | None = None) -> Report:
    floor = _SEV_RANK[min_severity]
    kept = [f for f in report.ranked() if _SEV_RANK[f.severity] >= floor]
    if max_findings is not None and len(kept) > max_findings:
        report.findings_cut = len(kept) - max_findings  # the JSON's summary.findings_cut
        report.notes.append(f"{report.findings_cut} lower-ranked finding(s) not shown")
        kept = kept[:max_findings]
    report.findings = kept
    return report
