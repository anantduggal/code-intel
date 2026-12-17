#!/usr/bin/env python3
"""Turn SWE-bench localization instances into agent A/B localization tasks, one fixture per base commit.

Why: on our hand-written tasks grep-only agents sit at an F1 ceiling of about 0.98, so code-intel can show parity but
never a gain. Real issue reports are harder: retrieval baselines find the edited function in the top 10 for only
10-35 % of SWE-bench Lite Django instances. That is headroom an agent with code-intel could use.

Truth is the published list of functions each gold patch edits (the ``edit_functions`` column of LocAgent's
annotation of SWE-bench Lite), a source outside code-intel. The gold patch itself supplies the evidence: each changed
line of the base-commit file, with its enclosing def from Python's ``ast``. This script refuses an instance when that
derivation disagrees with the published list, so ``check_tasks.py`` can verify every item mechanically.

    python eval/agent_ab/swe_loc.py --parquet <swe-bench-lite with edit_functions>.parquet \\
        --src-dir <dir with one `<repo>-<sha7>@<sha7>` checkout per base commit> \\
        --ids django__django-11179 django__django-13757 ... --split dev \\
        --out eval/agent_ab/tasks --fixtures eval/agent_ab/fixtures.yaml

Each instance's fixture is named ``<repo>-<sha7>`` (e.g. ``django-19fc637``); the harness keys sources, exports and
graphs by fixture, so every base commit gets its own graph.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

import yaml

_ASK = (
    "Below is an issue filed against this repository, at the commit checked out here. Which existing functions or "
    "methods must a fix change? Do not write the fix: find the function(s) or method(s) whose body has to be edited."
)
FIX_SIZE_HINT = " Most fixes edit one; a few edit two or three."  # true of SWE-bench Django; not of A11's DEV
QUESTION = _ASK + FIX_SIZE_HINT + "\n\nIssue:\n\n{issue}"
QUESTION_NO_HINT = _ASK + "\n\nIssue:\n\n{issue}"
# Ranked, up to 10, and scored like the retrieval tier (func@1/5/10, file@1/5, MRR): the agent tier's bar is func@10
ANSWER_SPEC = (
    "Rank up to 10 candidates, the most likely first, as `path:QualifiedName` (a method as `Class.method`). Only the "
    "first 10 are scored, by whether every function the real fix edits is among them, and by how high the first one "
    "ranks. Name only code that exists at this commit; a function the fix would add does not count."
)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")


class _Dumper(yaml.SafeDumper):
    """Multi-line strings (the issue text) as literal blocks, so a reviewer reads the task as the agent sees it."""


def _str(dumper: yaml.SafeDumper, s: str) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", s, style="|" if "\n" in s else None)


_Dumper.add_representer(str, _str)


def changed_old_lines(patch: str) -> dict[str, list[tuple[int, str, str]]]:
    """``{path: [(old line, '-' or '+', text), ...]}``. A removed line is itself; an added line is anchored on the
    old line just above the insertion point. A deleted file (``+++ /dev/null``) has no entry."""
    out: dict[str, list[tuple[int, str, str]]] = {}
    for section in _file_sections(patch.splitlines()):
        first_hunk = next((n for n, line in enumerate(section) if HUNK_RE.match(line)), len(section))
        heads = [line for line in section[:first_hunk] if line.startswith("+++ ")]
        if heads and heads[-1].startswith("+++ b/"):
            out.setdefault(heads[-1][6:], []).extend(_hunk_changes(section[first_hunk:]))
    return out


def _file_sections(lines: list[str]) -> list[list[str]]:
    """The lines after each ``diff --git`` line, one list per file."""
    sections: list[list[str]] = []
    for line in lines:
        if line.startswith("diff --git "):
            sections.append([])
        elif sections:
            sections[-1].append(line)
    return sections


def _hunk_changes(lines: list[str]) -> list[tuple[int, str, str]]:
    """The changed lines of one file's hunks, each placed on the old file's line numbers."""
    changes: list[tuple[int, str, str]] = []
    old = 0
    for line in lines:
        m = HUNK_RE.match(line)
        if m:  # "-16,0" inserts AFTER old line 16; "-16,3" starts AT old line 16
            old = int(m[1]) + 1 if m[2] == "0" else int(m[1])
        elif line.startswith("-"):
            changes.append((old, "-", line[1:]))
            old += 1
        elif line.startswith("+"):
            changes.append((max(old - 1, 1), "+", line[1:]))
        elif not line.startswith("\\"):  # context (a blank context line may have lost its leading space)
            old += 1
    return changes


def function_spans(src: str) -> list[tuple[int, int, str, int]]:
    """``(start, end, qualname, def column)`` of every function or method, OUTERMOST function level only: a def
    nested inside a function is part of that function (the published annotation names methods, not their inner
    helpers)."""
    spans: list[tuple[int, int, str, int]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.ClassDef):
                walk(ch, f"{prefix}{ch.name}.")
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                spans.append((start, ch.end_lineno or ch.lineno, f"{prefix}{ch.name}", ch.col_offset))
            elif not isinstance(ch, (ast.expr, ast.stmt)) or isinstance(ch, (ast.If, ast.Try, ast.With)):
                walk(ch, prefix)

    walk(ast.parse(src), "")
    return spans


def _indent(text: str) -> int:
    return len(text.expandtabs(8)) - len(text.expandtabs(8).lstrip())


def derive(patch: str, root: Path) -> tuple[list[str], dict[str, str]]:
    """The functions the patch edits, and one evidence line per function (preferring a removed line).

    An insertion is inside a function when that function holds the lines on both sides of it, or when it follows the
    function's last line and is indented deeper than its ``def`` (it extends the body). Anything else (a new function,
    module code, blank lines) edits no existing function."""
    found: dict[str, tuple[int, str]] = {}
    for rel, changes in changed_old_lines(patch).items():
        if rel.endswith(".py") and (root / rel).exists():
            src = (root / rel).read_text(encoding="utf-8", errors="replace")
            found |= {f"{rel}:{qual}": at for qual, at in _edited_functions(src, changes).items()}
    return sorted(found), {item: _evidence(root, item, *at) for item, at in found.items()}


def _edited_functions(src: str, changes: list[tuple[int, str, str]]) -> dict[str, tuple[int, str]]:
    """{qualname: (old line, kind)} of the first change inside each function, a removed line winning over an
    insertion (it quotes code the function really has)."""
    spans = function_spans(src)
    first_indent: dict[int, int] = {}  # anchor -> indent of the first non-blank line inserted there
    found: dict[str, tuple[int, str]] = {}
    for ln, kind, text in changes:
        hit = _changed_function(spans, ln, kind, text, first_indent)
        if hit and (hit[2] not in found or (kind == "-" and found[hit[2]][1] == "+")):
            found[hit[2]] = (ln, kind)
    return found


def _changed_function(
    spans: list[tuple[int, int, str, int]], ln: int, kind: str, text: str, first_indent: dict[int, int]
) -> tuple[int, int, str, int] | None:
    """The function one changed line edits, or None."""
    if kind == "-":
        return _span_at(spans, ln)
    if not text.strip():
        return None
    # judge an inserted block by its first line: a new `def` at column 0 has a deeper-indented body
    indent = first_indent.setdefault(ln, _indent(text))
    before, after = _span_at(spans, ln), _span_at(spans, ln + 1)
    return before if before and (before == after or indent > before[3]) else None


def _span_at(spans: list[tuple[int, int, str, int]], line: int) -> tuple[int, int, str, int] | None:
    return next((sp for sp in spans if sp[0] <= line <= sp[1]), None)


EVIDENCE_KIND = {"-": "a line the gold patch removes or rewrites", "+": "the line the gold patch inserts after"}


def _evidence(root: Path, item: str, ln: int, kind: str) -> str:
    rel, qual = item.split(":", 1)
    code = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()[ln - 1].strip()
    code = code[:70].replace('"', "'")  # one quote style, so the evidence line stays a plain YAML scalar
    return f"{rel}:{ln} {code} ({qual}: {EVIDENCE_KIND[kind]})"


# what the prompt adds after "<owner>/<repo> at commit <sha7> (<month>)"; a repo without an entry gets nothing
REPO_KIND = {"django": "the Python web framework"}


def main() -> int:
    a = _args()
    rows = _instances(a.parquet, a.ids)
    fixtures_path = Path(a.fixtures)
    fixtures = yaml.safe_load(fixtures_path.read_text()) or {}
    new_fx: list[str] = []
    bad = 0
    for iid in a.ids:
        r = rows[iid]
        fx, root = _checkout(r, Path(a.src_dir))
        task = make_task(iid, r, fx, root, a.split)
        if task is None:
            bad += 1
            continue
        _write_task(Path(a.out) / f"{task['id']}.yaml", task, iid)
        if fx not in fixtures:
            fixtures[fx] = _fixture(r)
            new_fx.append(fx)
        print(f"ok   {task['id']} ({task['split']}, {len(task['truth']['items'])} items) {fx}")
    if new_fx:
        with fixtures_path.open("a") as f:
            f.write("# SWE-bench Lite localization tasks (swe_loc.py): one fixture per base commit.\n")
            f.write(yaml.safe_dump({k: fixtures[k] for k in new_fx}, sort_keys=False, width=118))
    return 1 if bad else 0


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--parquet", required=True, help="SWE-bench-style parquet with an edit_functions column")
    ap.add_argument("--ids", nargs="+", required=True)
    # one split per batch, fixed before any run: Django is the localization DEV set, other repos are HELD-OUT
    ap.add_argument("--split", required=True, choices=["dev", "held-out"])
    ap.add_argument("--src-dir", required=True, help="holds <repo>-<sha7>@<sha7> checkouts at each base commit")
    ap.add_argument("--out", required=True, help="task directory")
    ap.add_argument("--fixtures", required=True, help="fixtures.yaml to append the per-commit fixtures to")
    return ap.parse_args()


def _instances(parquet: str, ids: list[str]) -> dict[str, dict]:
    import pyarrow.parquet as pq

    rows = {r["instance_id"]: r for r in pq.read_table(parquet).to_pylist() if r["instance_id"] in set(ids)}
    missing = sorted(set(ids) - set(rows))
    if missing:
        raise SystemExit(f"not in {parquet}: {missing}")
    return rows


def _checkout(r: dict, src_dir: Path) -> tuple[str, Path]:
    """The instance's fixture name (``<repo>-<sha7>``) and its checkout at the base commit."""
    sha7 = r["base_commit"][:7]
    fx = f"{r['repo'].split('/')[1]}-{sha7}"
    root = src_dir / f"{fx}@{sha7}"
    if not root.is_dir():
        raise SystemExit(f"{r['instance_id']}: no checkout at {root}")
    return fx, root


def make_task(iid: str, r: dict, fx: str, root: Path, split: str) -> dict | None:
    """The task for one instance, or None (reported) when the gold patch does not re-derive the published list."""
    published = sorted(r["edit_functions"] or [])
    derived, evidence = derive(r["patch"], root)
    if not published or derived != published:
        print(f"SKIP {iid}: derived {derived} != published {published}", file=sys.stderr)
        return None
    return {
        "id": f"{r['repo'].split('/')[1]}-swe-{iid.rsplit('-', 1)[1]}",
        "repo": fx,
        "class": "localization",
        "tier": "swe",
        "split": split,
        "source": f"SWE-bench Lite {iid}",
        "question": QUESTION.format(issue=_readable(r["problem_statement"])),
        "answer_spec": ANSWER_SPEC,
        "scoring": {"metric": "loc", "k": 10},
        "truth": {
            "items": published,
            "source": "swe-bench-gold-patch",
            "method": "the published edit_functions of this instance (LocAgent's annotation of SWE-bench Lite), "
            "re-derived from the gold patch with Python's ast at the base commit: the outermost "
            "function or method enclosing each changed line. The two agree.",
            "evidence": [evidence[i] for i in published],
        },
    }


def _readable(issue: str) -> str:
    # whitespace only: trailing blanks and tabs would force YAML's quoted style, unreadable at review time
    return "\n".join(ln.rstrip().expandtabs(4) for ln in issue.strip().splitlines())


def _write_task(path: Path, task: dict, iid: str) -> None:
    text = yaml.dump(task, Dumper=_Dumper, sort_keys=False, width=118, allow_unicode=True)
    if yaml.safe_load(text) != task:
        raise SystemExit(f"{iid}: the task does not survive a YAML round trip")
    path.write_text(text)


def _fixture(r: dict) -> dict:
    owner, repo = r["repo"].split("/")
    sha = r["base_commit"]
    kind = f", {REPO_KIND[repo]}" if repo in REPO_KIND else ""
    return {
        "url": f"https://github.com/{owner}/{repo}",
        "sha": sha,
        "tag": sha[:7],
        "dir": repo,
        "describe": f"{owner}/{repo} at commit {sha[:7]} ({(r.get('created_at') or '')[:7]}){kind}",
    }


if __name__ == "__main__":
    raise SystemExit(main())
