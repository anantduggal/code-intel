"""Install the agent skill pack into a repository: ``code-intel setup --skills``.

The pack is the folders next to this file that hold a ``SKILL.md`` (the Agent Skills format: YAML front matter with
``name`` and ``description``, then the procedure). What is written, per agent:

| agent | skills | always-loaded index |
|---|---|---|
| Claude Code | ``.claude/skills/<name>/`` (also loadable by the Skill tool) | a managed block in ``CLAUDE.md`` |
| Codex, Cursor, others | ``.agents/skills/<name>/`` | a managed block in ``AGENTS.md`` (Cursor reads both) |

Why an always-loaded index as well as skills: an agent decides from what is in its context. In a published agent
eval an available skill was never invoked in 56 % of cases, while always-loaded text was always read. So the index
maps each question type to its procedure.

What is written stays in the project as it is, whatever version of code-intel is installed later. So neither the files nor the
index hold a procedure: both name the command that prints the one of the installed version, ``code-intel skill NAME``.

Every installed file ends with a marker line. A file without it was written by someone else and is never overwritten
or removed. Idempotent; ``dry_run`` and ``remove`` work as for ``setup``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from code_intel.agent.setup import Change, _write, apply_text_block, leads_out, refuse_read_only

MARKER = "<!-- managed by `code-intel setup --skills`; rewritten on every run -->"
BLOCK_START = "<!-- code-intel-skills:start -->"
BLOCK_END = "<!-- code-intel-skills:end -->"
PREFIX = "code-intel-"  # every skill of the pack is named so; a folder with it and the marker is ours
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
#: Where an agent loads skills from, and the always-loaded file its index goes in. Claude Code does not read AGENTS.md
#: when a CLAUDE.md exists; Codex and Cursor both read AGENTS.md and .agents/skills.
_HOMES = {"claude": (".claude/skills", "CLAUDE.md")}
_SHARED_HOME = (".agents/skills", "AGENTS.md")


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


def procedure(skill: Skill) -> str:
    """What an agent follows: the text behind the front matter, and the rules for all of them."""
    return _FRONT.sub("", (skill.folder / "SKILL.md").read_text(encoding="utf-8")).strip() + f"\n\n{RULES}\n"


def _file(skill: Skill) -> str:
    """The skill as it is written into a project: when to use it, and the command that prints the procedure."""
    front = yaml.safe_dump({"name": skill.name, "description": skill.description}, sort_keys=False, allow_unicode=True, width=10_000)
    return f"---\n{front}---\n\nRun `{_command(skill)}` once, before anything else, and follow what it prints.\n\n{MARKER}\n"


def _command(skill: Skill) -> str:
    return f"code-intel skill {skill.name.removeprefix(PREFIX)}"


def install_files(dest_root: Path, skills: list[Skill], *, dry_run: bool, remove: bool) -> list[Change]:
    """Write each skill to ``dest_root/<name>/SKILL.md``, or take the files out again; either way, take out our files of
    a skill the pack no longer ships (renamed or dropped in a later release). A file there without the marker is
    someone else's: it is reported as refused and never touched."""
    planned = [p for s in skills if (p := _plan(dest_root / s.name / "SKILL.md", None if remove else _file(s)))]
    planned += [(Change(path, "removed", "no longer in the pack"), "") for path in _stale(dest_root, skills)]
    if not dry_run:
        for change, text in planned:
            _apply(change, text)
        _prune_empty_dirs(dest_root, also_root=remove)
    return [change for change, _ in planned]


def renew_files(repo: Path, dry_run: bool = False) -> list[Change]:
    """Our skill files that are in the project, as this version writes them; one of a skill that the pack no longer ships is taken out. What
    a link leads to is not the project's."""
    shipped = {skill.name: skill for skill in pack()}
    changes: list[Change] = []
    for home in (_HOMES["claude"][0], _SHARED_HOME[0]):
        for path in sorted((repo / home).glob(PREFIX + "*/SKILL.md")):
            if path.is_symlink() or leads_out(repo, str(path.relative_to(repo))) is not None:
                continue
            try:
                if MARKER not in path.read_text(encoding="utf-8", errors="replace"):
                    continue
                skill = shipped.get(path.parent.name)
                planned = _plan(path, _file(skill) if skill else None)
                if planned is not None and planned[0].action != "unchanged":
                    refuse_read_only(path)
                    if not dry_run:
                        _apply(*planned)
                        if skill is None and not any(path.parent.iterdir()):
                            path.parent.rmdir()
                    changes.append(planned[0])
            except OSError as exc:
                changes.append(Change(path, "refused", str(exc)))
    return changes


def _plan(dest: Path, text: str | None) -> tuple[Change, str] | None:
    """The change for one file and the text to write (``""`` unless it is a write); ``text`` None means take it out,
    and then None when it is not there."""
    existing = dest.read_text(encoding="utf-8", errors="replace") if dest.is_file() else None
    if existing is not None and MARKER not in existing:
        return Change(dest, "refused", "not written by code-intel; left alone"), ""
    if text is None:
        return (Change(dest, "removed"), "") if existing is not None else None
    if existing == text:
        return Change(dest, "unchanged"), ""
    return Change(dest, "created" if existing is None else "updated"), text


def _stale(dest_root: Path, skills: list[Skill]) -> list[Path]:
    """Our files in a ``code-intel-*`` skill folder the pack does not ship. A file there without the marker is the
    user's own: not listed."""
    shipped = {s.name for s in skills}
    return [
        p
        for p in sorted(dest_root.glob(PREFIX + "*/**/*"))
        if p.is_file() and p.relative_to(dest_root).parts[0] not in shipped and MARKER in p.read_text(encoding="utf-8", errors="replace")
    ]


def _apply(change: Change, text: str) -> None:
    if change.action == "removed":
        change.path.unlink()
    elif change.action in ("created", "updated"):
        _write(change.path, text, dry_run=False)


def _prune_empty_dirs(dest_root: Path, *, also_root: bool) -> None:
    """Empty ``code-intel-*`` folders, deepest first; after a remove, the skills folder and its parent too if empty."""
    ours = sorted((d for d in dest_root.glob(PREFIX + "*/**") if d.is_dir()), key=lambda d: -len(d.parts))
    for d in [*ours, *((dest_root, dest_root.parent) if also_root else ())]:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()


#: Per skill, for the always-loaded index: the question it answers. Every skill in the pack must have an entry (a test checks).
INDEX: dict[str, str] = {
    "code-intel-call-sites": "who calls X, every use of X",
    "code-intel-impact": "what breaks if X changes, which tests to run",
    "code-intel-change": "remove a flag, drop/rename/migrate an API, change a config key",
    "code-intel-safe-delete": "is X dead, can it be deleted",
    "code-intel-why": "why is X this way, is a workaround still needed",
}
#: Issue questions get a method, not a procedure: on 50 localization tasks a procedure file cost tokens and changed
#: nothing the agent did (docs/decisions/0095).
ISSUE_LINE = (
    "- an issue, bug or stack trace (which code to change): Grep each quoted message and each name it gives, read the "
    "code around the hits, and run `code-intel where <name>` for a name Grep cannot place. No procedure."
)
#: Behind each procedure.
RULES = (
    "Rules: (1) A caller list is complete when it says so (`Whole`, or `Open: 0` from `code-intel sites`), or once every line it "
    "leaves open is decided. Never look up the names in an answer of `impact` again: it has followed them as deep as you asked; run only a command that it gives itself. (2) "
    "Credit a call inside a nested function to that function. (3) Find literal text (messages, keys) with Grep. (4) When graph, grep "
    "and source disagree, the source wins: say so. (5) Run commands that do not depend on each other in one message."
)


def index_block(skills: list[Skill]) -> str:
    """The always-loaded block: per question, the command that prints its procedure."""
    lines = [
        BLOCK_START,
        "## Code questions: first the procedure, then the answer",
        "",
        "For one of these questions run its command once, before anything else, and follow what it prints. "
        "Every `code-intel` command there is read-only.",
        "",
        *(f"- {INDEX.get(s.name, s.description)}: `{_command(s)}`" for s in skills),
        ISSUE_LINE,
        BLOCK_END,
    ]
    return "\n".join(lines) + "\n"


def install_skills(repo: Path, agents: list[str], *, dry_run: bool = False, remove: bool = False) -> list[Change]:
    """Install (or with ``remove`` take out) the skill pack for the given agents, named as ``setup --agents`` names
    them (``setup`` checks the names)."""
    repo = repo.resolve()
    skills = pack()
    changes: list[Change] = []
    for skills_dir, index in dict.fromkeys(_HOMES.get(a.strip().lower(), _SHARED_HOME) for a in agents if a.strip()):
        changes += install_files(repo / skills_dir, skills, dry_run=dry_run, remove=remove)
        block = None if remove else index_block(skills)
        changes.append(apply_text_block(repo / index, block, dry_run, start=BLOCK_START, end=BLOCK_END))
    return changes
