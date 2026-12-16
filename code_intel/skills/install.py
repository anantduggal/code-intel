"""Install the agent skill pack into a repository: ``code-intel setup --skills``.

The pack is the folders next to this file that hold a ``SKILL.md`` (the Agent Skills format: YAML front matter with
``name`` and ``description``, then the procedure). What is written, per agent:

| agent | skills | always-loaded index |
|---|---|---|
| Claude Code | ``.claude/skills/<name>/`` (also loadable by the Skill tool) | a managed block in ``CLAUDE.md`` |
| Codex, Cursor, others | ``.agents/skills/<name>/`` | a managed block in ``AGENTS.md`` (Cursor reads both) |

Why an always-loaded index as well as skills: an agent decides from what is in its context. In a published agent
eval an available skill was never invoked in 56 % of cases, while always-loaded text was always read. So the index
(about 15 lines) maps each question type to the file holding its procedure, and states the three rules that matter
before any procedure is read; the procedures themselves load only when needed. The index points at the file, so a
plain Read works where the Skill tool is unavailable.

Every installed file ends with a marker line. A file without it was written by someone else and is never overwritten
or removed. Idempotent; ``dry_run`` and ``remove`` work as for ``setup``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from code_intel.agent.setup import apply_text_block

MARKER = "<!-- managed by `code-intel setup --skills`; rewritten on every run -->"
BLOCK_START = "<!-- code-intel-skills:start -->"
BLOCK_END = "<!-- code-intel-skills:end -->"
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
#: `apply_text_block`'s actions in this module's words.
_BLOCK_ACTION = {"created": "write", "updated": "write", "removed": "remove"}


@dataclass
class Change:
    """One file the install wrote, left, refused or removed."""

    action: str  # write | unchanged | refused | remove | absent (an index block that was not there)
    path: Path
    detail: str = ""

    def line(self, root: Path) -> str:
        """The change as one report line, its path relative to ``root``."""
        try:
            rel = self.path.relative_to(root)
        except ValueError:
            rel = self.path
        return f"{self.action:9} {rel}" + (f"  ({self.detail})" if self.detail else "")


@dataclass
class Skill:
    """A skill of the pack: its source folder and its front matter."""

    folder: Path
    name: str
    description: str


def front_matter(text: str) -> dict[str, str]:
    """A SKILL.md's front matter, read as YAML the way agents read it; ``{}`` when it is missing or not valid YAML
    (an agent would then load the skill with no name or description, so the pack must not ship it)."""
    m = _FRONT.match(text)
    try:
        data = yaml.safe_load(m.group(1)) if m else None
    except yaml.YAMLError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def pack() -> list[Skill]:
    """The skills shipped with this package, sorted by name."""
    out: list[Skill] = []
    for skill_md in sorted(Path(__file__).resolve().parent.glob("*/SKILL.md")):
        fm = front_matter(skill_md.read_text(encoding="utf-8"))
        if fm.get("name") and fm.get("description"):
            out.append(Skill(skill_md.parent, fm["name"], fm["description"]))
    return out


def _files(skill: Skill) -> list[tuple[Path, str]]:
    return [
        (p, p.relative_to(skill.folder).as_posix()) for p in sorted(skill.folder.rglob("*")) if p.is_file() and "__pycache__" not in p.parts
    ]


def install_files(dest_root: Path, skills: list[Skill], *, dry_run: bool, remove: bool) -> list[Change]:
    """Copy each skill folder to ``dest_root/<name>/``, or take the copies out again. A file there without the marker
    is someone else's: it is reported as refused and never touched."""
    planned = [p for s in skills for src, rel in _files(s) if (p := _plan(src, dest_root / s.name / rel, remove))]
    if not dry_run:
        for change, text in planned:
            _apply(change, text)
        if remove:
            _prune_empty_dirs(dest_root, skills)
    return [change for change, _ in planned]


def _plan(src: Path, dest: Path, remove: bool) -> tuple[Change, str] | None:
    """The change for one file and the text to write (``""`` unless it is a write); None when removing a file that
    is not there."""
    existing = dest.read_text(encoding="utf-8") if dest.is_file() else None
    if existing is not None and MARKER not in existing:
        return Change("refused", dest, "not written by code-intel; left alone"), ""
    if remove:
        return (Change("remove", dest), "") if existing is not None else None
    text = src.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + MARKER + "\n"
    return (Change("unchanged", dest), "") if existing == text else (Change("write", dest), text)


def _apply(change: Change, text: str) -> None:
    if change.action == "remove":
        change.path.unlink()
    elif change.action == "write":  # through a temporary file, so a reader never sees half a skill
        change.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = change.path.with_name(change.path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(change.path)


def _prune_empty_dirs(dest_root: Path, skills: list[Skill]) -> None:
    """After a remove: the folders the pack created, deepest first, then the skills folder and its parent, if empty."""
    created = {dest_root / s.name / d.relative_to(s.folder) for s in skills for d in [s.folder, *(p.parent for p in s.folder.rglob("*"))]}
    for d in [*sorted(created, key=lambda p: -len(p.parts)), dest_root, dest_root.parent]:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()


#: The question each skill answers, as one short line for the always-loaded index (the description is longer and
#: is what Claude Code's own skill list shows). Every skill in the pack must have one (a test checks).
WHEN: dict[str, str] = {
    "code-intel-call-sites": "who calls X, every use of X, before renaming X or changing its signature",
    "code-intel-impact": "what breaks if X changes, its callers two levels up, which tests to run",
    "code-intel-localize": "an issue, bug report or stack trace: which functions must the fix change",
    "code-intel-change": "remove a flag, drop or rename or migrate an API, change a config key: every site",
    "code-intel-safe-delete": "is X dead or unused, can it be deleted",
    "code-intel-why": "why is X written this way, is this workaround still needed",
}


def index_block(skills: list[Skill], skills_dir: str) -> str:
    """The always-loaded block: three rules, then which procedure file to read for which question."""
    lines = [
        BLOCK_START,
        "## Code questions: run the procedure, then answer",
        "",
        "Before answering any of these, Read the procedure file named and follow its steps. Its `code-intel` commands are read-only.",
        "",
    ]
    for s in skills:
        lines.append(f"- {WHEN.get(s.name, s.description)}: `{skills_dir}/{s.name}/SKILL.md`")
    lines += [
        "",
        "Rules: (1) Run `code-intel sites X` before calling any list of X's callers complete, and call it complete "
        "only when it prints `Open: 0` or you have decided every open line. (2) Credit a call inside a nested function "
        "to the nested function. (3) Find literal text (an error message, a string, a config key) with plain Grep. "
        "(4) When the graph, grep and the source disagree, the source file wins: report each disagreement.",
        BLOCK_END,
    ]
    return "\n".join(lines) + "\n"


def install_skills(repo: Path, agents: list[str], *, dry_run: bool = False, remove: bool = False) -> list[Change]:
    """Install (or with ``remove`` take out) the skill pack for the given agents."""
    repo = repo.resolve()
    skills = pack()
    changes: list[Change] = []
    targets: list[tuple[Path, str]] = []  # (index file, skills folder it points at)
    if "claude" in agents:  # Claude Code does not read AGENTS.md when a CLAUDE.md exists: its index goes in CLAUDE.md
        changes += install_files(repo / ".claude" / "skills", skills, dry_run=dry_run, remove=remove)
        targets.append((repo / "CLAUDE.md", ".claude/skills"))
    if any(a != "claude" for a in agents):  # Codex and Cursor both read AGENTS.md and .agents/skills
        changes += install_files(repo / ".agents" / "skills", skills, dry_run=dry_run, remove=remove)
        targets.append((repo / "AGENTS.md", ".agents/skills"))
    for path, folder in targets:
        block = None if remove else index_block(skills, folder)
        ch = apply_text_block(path, block, dry_run, start=BLOCK_START, end=BLOCK_END)
        changes.append(Change(_BLOCK_ACTION.get(ch.action, ch.action), path, ch.detail))
    return changes
