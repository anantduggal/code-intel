"""Review skills on demand, for an agent reviewing a change: names first, a skill's checks when asked, a view when asked.

Three steps, each paid only when the agent takes it:
- ``review_skills(ref)`` names the skills whose triggers fire on the change, where and why. Each costs a line.
- ``review_skill(name)`` gives one skill's checks and the views it reads.
- ``review_view(ref, node, view)`` gives one view for one symbol, by the review's fact ids.

These are the same skills, triggers and views as ``code-intel review --skills`` (:mod:`code_intel.review.skills`).
"""

from __future__ import annotations

from pathlib import Path

from code_intel.review import skills as review_skills
from code_intel.review.views import REGISTRY, Views


def _report(repo: Path, ref: str):
    from code_intel.review.engine import review

    return review(repo, ref, cache_dir=repo / ".code-intel" / "review-cache")


def format_matches(repo: Path, ref: str) -> str:
    report = _report(repo, ref)
    if report.context is None:
        return f"## Review skills for {ref}: none\n\nThe change has no code the graph could read."
    found = review_skills.match(review_skills.change_of(report))
    lines = [f"## Review skills for {ref}: {len(found)} match"]
    for m in found:
        where = ", ".join(m.targets[:5]) + (f" and {len(m.targets) - 5} more" if len(m.targets) > 5 else "")
        lines += [f"- **{m.skill.name}**: {m.skill.description}", f"  on {where}; fired by {'; '.join(m.why)}"]
    if found:
        lines += ["", "Next: review_skill(name) for its checks; review_view(ref, node, view) for what it reads."]
    return "\n".join(lines)


def format_skill(name: str) -> str:
    try:
        skill = review_skills.get(name)
    except KeyError:
        return f"No review skill `{name}`. Known: {', '.join(sorted(review_skills.catalog()))}."
    views = ", ".join(f"{v}{'' if v in REGISTRY else ' (not in this build)'}" for v in skill.views) or "none"
    return f"## {skill.name}\n{skill.description}\n\n{skill.body()}\n\nViews it reads: {views}"


def format_view(repo: Path, ref: str, node: str, view: str) -> str:
    if view not in REGISTRY:
        return f"No view `{view}` in this build. Views: {', '.join(sorted(REGISTRY))}."
    lines = Views(_report(repo, ref)).get(view, node)
    return f"## {view} of `{node}` in {ref}: {len(lines)}\n" + ("\n".join(lines) if lines else "Nothing to show.")
