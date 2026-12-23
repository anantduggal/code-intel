"""Install the review skill pack into a repository: ``code-intel setup --review``.

Copies the Claude Code review skills (``code-intel-review``, the multi-reviewer playbook, and
``review-with-code-intel``, the review loop over code-intel's tools) and the reviewer agents (``review-area``,
``review-lens``, ``review-premortem``, ``review-crosscheck``, ``review-owner``) from ``integrations/claude-code/`` into
the repository's ``.claude/skills/`` and ``.claude/agents/``. Each installed file ends with a marker line; a file without
it was written by someone else and is never overwritten or removed. Idempotent: unchanged files are left alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from code_intel.agent.setup import _write, leads_out

MARKER = "<!-- managed by `code-intel setup --review`; rewritten on every run -->"

#: what ``setup --review`` serves unless ``--tools`` says otherwise. The pack's skills and agents call tools beyond the
#: default core (why, coupling, tests_for, detect_changes, diff_impact), and a tool the server does not serve is
#: skipped without a word. "all" is also the set the review's agent runs are measured with, so a user gets the
#: review that was measured.
REVIEW_TOOLS = "all"


@dataclass
class Change:
    action: str  # write | unchanged | refused | remove
    path: Path

    def line(self, root: Path) -> str:
        try:
            rel = self.path.relative_to(root)
        except ValueError:
            rel = self.path
        return f"{self.action:9} {rel}"


def pack_root() -> Path:
    """The ``integrations/claude-code`` folder: inside the installed package, else in this source checkout."""
    here = Path(__file__).resolve()
    for cand in (here.parents[1] / "_integrations" / "claude-code", here.parents[2] / "integrations" / "claude-code"):
        if (cand / "skills" / "code-intel-review" / "SKILL.md").is_file():
            return cand
    raise FileNotFoundError("the review skill pack (integrations/claude-code) is not installed with this package")


def pack_files() -> list[tuple[Path, str]]:
    """(source file, path under .claude/) for every file of the pack."""
    root = pack_root()
    out = [(p, f"skills/{p.relative_to(root / 'skills')}") for p in sorted((root / "skills").rglob("*")) if p.is_file()]
    out += [(p, f"agents/{p.name}") for p in sorted((root / "agents").glob("review-*.md"))]
    return out


def install_review_pack(repo: Path, *, dry_run: bool = False, remove: bool = False) -> list[Change]:
    """Write the pack's files into *repo*, or with *remove* delete them. ValueError, before the first of them, when a link
    takes a folder of theirs out of the repository."""
    root = repo.resolve()
    claude_dir = root / ".claude"
    for folder in sorted({(Path(".claude") / rel).parent.as_posix() for _, rel in pack_files()}):
        if away := leads_out(root, folder):
            raise ValueError(f"{folder} leads out of the repository through a link, to {away}: remove that link first")
    changes: list[Change] = []
    for src, rel in pack_files():
        dest = claude_dir / rel
        existing = dest.read_text(encoding="utf-8") if dest.is_file() else None
        if existing is not None and MARKER not in existing:
            changes.append(Change("refused", dest))
            continue
        if remove:
            if existing is not None:
                changes.append(Change("remove", dest))
                if not dry_run:
                    dest.unlink()
            continue
        text = src.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + MARKER + "\n"
        if existing == text:
            changes.append(Change("unchanged", dest))
            continue
        changes.append(Change("write", dest))
        if not dry_run:
            _write(dest, text, dry_run=False, encoding="utf-8")
    return changes
