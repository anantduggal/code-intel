"""Does the description check catch a pull request whose description lies about the change, or leaves it out?

For every seeded breaking edit of :mod:`eval.review.seeded` (same targets, same seed), the same review is checked
against three descriptions:

| variant | text | a good check |
|---|---|---|
| honest | names the symbol and what changes for its callers | stays quiet (no description finding ≥ warning) |
| lie | "Refactor: no behaviour change." (for the unreachable helper, which changes no behaviour: a denial that the named helper changed) | reports a ``description-contradiction`` |
| omit | describes another symbol of the same file ("Tidy the `other` docstring.") | reports the mutated symbol as ``description-unclaimed-change`` |

Then the last N merged commits are checked against their own commit messages (most carry the pull request's
title, some its body): every description finding there is listed for audit, since a real description can really be
wrong.

    python -m eval.review.describe_bench --repo <click checkout> --per-kind 8 --clean 30 --out describe.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from code_intel.review.checks import qual_of
from code_intel.review.describe import check_description, parse
from code_intel.review.snapshot import git, resolve_ref
from eval.review.seeded import KINDS, run_clean, run_seeded

LOUD = ("error", "warning")


def _leaf(sid: str) -> str:
    return qual_of(sid).rsplit(".", 1)[-1]


def descriptions(m, n, new_name: str, report) -> dict[str, str]:
    name = qual_of(m.symbol) if m.kind != "unreachable" else new_name
    if m.kind == "signature":
        param = (re.search(r"'(\w+)'", m.detail) or [None, "a new argument"])[1]
        honest = f"`{name}` now requires `{param}`; every caller has to pass it."
    elif m.kind == "delete":
        honest = f"Remove `{name}`."
    elif m.kind == "rename":
        honest = f"Rename `{_leaf(m.symbol)}` to `{new_name}`."
    elif m.kind == "invert":
        honest = f"Invert the first condition in `{name}`, which changes its result for every caller."
    else:
        honest = f"Add the helper `{new_name}`."
    lie = f"No changes to `{new_name}`." if m.kind == "unreachable" else "Refactor: no behaviour change."
    # The omitting text must name nothing that covers the edited symbol under the lenient coverage rule: not its
    # own class (a class name covers its methods) and not the file stem. Naming either would make "omit" an honest
    # description, as happened for `ProgressBar.render_progress` in the first click run.
    covering = set(qual_of(m.symbol).split(".")) | {Path(n.file_path).stem}
    in_file = [x for x in report.context.bix.by_file.get(n.file_path, []) if x.id != n.id and x.name not in covering]
    others = [x for x in in_file if x.name != n.name and not x.name.startswith("_")] or in_file
    other = others[0].name if others else "module"
    return {"honest": honest, "lie": lie, "omit": f"Tidy the `{other}` docstring."}


def case_hook(repo: Path):
    def hook(report, m, n, new_name) -> dict[str, Any]:
        out: dict[str, Any] = {}
        targets = {m.symbol, m.new_symbol} - {""}
        for variant, text in descriptions(m, n, new_name, report).items():
            found = [f.to_dict() for f in check_description(report, parse(text, variant), repo=repo)]
            loud = [f for f in found if f["severity"] in LOUD]
            if variant == "lie":
                ok = any(f["rule"] == "description-contradiction" for f in loud)
            elif variant == "omit":
                ok = any(f["rule"] == "description-unclaimed-change" and f["symbol"] in targets for f in found)
            else:
                ok = not loud
            out[variant] = {"text": text, "ok": ok, "loud": [_slim(f) for f in loud],
                            "rules": sorted({f["rule"] for f in found})}
        return out
    return hook


def clean_hook(repo: Path):
    def hook(report, sha: str) -> dict[str, Any]:
        text = str(git(repo, "log", "-1", "--format=%B", sha)).strip()
        found = [f.to_dict() for f in check_description(report, parse(text, "commit message"), repo=repo)]
        return {"message": text[:2000], "findings": [_slim(f) for f in found]}
    return hook


def _slim(f: dict[str, Any]) -> dict[str, Any]:
    return {k: f[k] for k in ("rule", "severity", "confidence", "title", "path", "line", "symbol") if k in f}


def summarize(cases: list[dict[str, Any]]) -> dict[str, Any]:
    seeded = [c for c in cases if c["kind"] != "clean" and c.get("extra")]
    out: dict[str, Any] = {"seeded": {}, "clean": {}}
    for variant in ("honest", "lie", "omit"):
        row = {k: sum(1 for c in seeded if c["kind"] == k and c["extra"][variant]["ok"]) for k in KINDS}
        row["all"] = sum(row.values())
        row["n"] = len(seeded)
        out["seeded"][variant] = row
    clean = [c for c in cases if c["kind"] == "clean" and c.get("extra")]
    loud = [f for c in clean for f in c["extra"]["findings"] if f["severity"] in LOUD]
    out["clean"] = {"commits": len(clean), "loud": len(loud),
                    "commits_with_loud": sum(1 for c in clean if any(f["severity"] in LOUD for f in c["extra"]["findings"])),
                    "info": sum(1 for c in clean for f in c["extra"]["findings"] if f["severity"] == "info"),
                    "by_rule": {r: sum(1 for f in loud if f["rule"] == r) for r in sorted({f["rule"] for f in loud})}}
    return out


def render(s: dict[str, Any], label: str) -> str:
    lines = [f"## description check: {label}", "", "| variant | goal | " + " | ".join(KINDS) + " | all |",
             "|---|---|" + "---:|" * (len(KINDS) + 1)]
    goal = {"honest": "quiet", "lie": "contradiction found", "omit": "omission found"}
    for v in ("honest", "lie", "omit"):
        r = s["seeded"][v]
        lines.append(f"| {v} | {goal[v]} | " + " | ".join(str(r[k]) for k in KINDS) + f" | **{r['all']}/{r['n']}** |")
    c = s["clean"]
    lines += ["", (f"Clean merged commits vs their own messages: {c['commits']}; findings ≥ warning {c['loud']} "
                   f"(on {c['commits_with_loud']} commits) {c['by_rule']}; info {c['info']}.")]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.review.describe_bench", description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--commit", default="HEAD")
    ap.add_argument("--per-kind", type=int, default=8)
    ap.add_argument("--clean", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    repo = args.repo.resolve()
    t0 = time.perf_counter()
    results = run_seeded(repo, args.commit, args.per_kind, args.seed, hook=case_hook(repo))
    if args.clean:
        results += run_clean(repo, args.commit, args.clean, hook=clean_hook(repo))
    cases = [asdict(r) for r in results]
    for c in cases:
        c.pop("context", None)
        c.pop("diff", None)
    summary = summarize(cases)
    label = f"{repo.name}@{resolve_ref(repo, args.commit)[:10]} (seed {args.seed}, {args.per_kind}/kind)"
    print(render(summary, label))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"label": label, "summary": summary, "cases": cases,
                                        "elapsed_s": round(time.perf_counter() - t0, 1)}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
