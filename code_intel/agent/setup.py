"""``code-intel setup``: connect a repository's graph to coding agents in one step.

For each agent it registers the code-intel MCP server (stdio) in the project's config, and writes a short managed
block of trigger rules into the file that agent always loads.

| agent | MCP server registration | rules block |
|---|---|---|
| Claude Code | ``.mcp.json`` | ``CLAUDE.md`` |
| Codex | ``.codex/config.toml`` (Codex reads it for trusted projects) | ``AGENTS.md`` |
| Cursor | ``.cursor/mcp.json`` | ``.cursor/rules/code-intel.mdc`` |

``--grep-hook`` (opt-in, Claude Code only) adds a PostToolUse hook in ``.claude/settings.local.json``. After every
Grep it adds the graph's view of the hits to the agent's context: the symbol each hit is in, the callee each call
resolves to, and the resolved callers of an identifier in the pattern. It reaches agents through the tool they
already use (``code_intel/agent/grep_hook.py``). The file is the personal settings file, because the command holds
this machine's interpreter and install paths. ``--no-mcp`` leaves the MCP registration and the rules alone, so with
``--grep-hook`` only the hook is set up.

Why the rules block: agents default to grep. A tool the agent never calls adds nothing and still costs its definition
tokens on every request. In our agent A/B runs, a connected server was never called, even with a steering note in
the system prompt. Short trigger rules in always-loaded context aim the agent at the graph exactly for the structural
questions where grep is expensive or wrong (callers through ``self`` / ``super()`` / overrides, transitive impact),
and they leave literal-text search to grep.

Every write is idempotent:
- The rules sit between ``<!-- code-intel:start -->`` and ``<!-- code-intel:end -->``, and only that block is ever
  rewritten.
- In JSON configs only the ``codeintel`` server entry is set, and the other servers are kept.
- An unparsable existing config is refused, never overwritten.

``--dry-run`` shows what would change, and ``--remove`` takes everything out again.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_intel.mcp.surface import ENV_LONG_ANSWERS, LONG_ANSWERS

ENV_TOOLS = "CODE_INTEL_TOOLS"  # the server reads its tool groups from this variable
SERVER_NAME = "codeintel"  # Claude Code shows the tools as mcp__codeintel__<tool>
BLOCK_START = "<!-- code-intel:start -->"
BLOCK_END = "<!-- code-intel:end -->"
TOML_START = "# code-intel:start (managed by `code-intel setup`; rewritten on every run)"
TOML_END = "# code-intel:end"
MAX_BLOCK_LINES = 120
AGENTS = ("claude", "codex", "cursor")

# The tools served before the surface became selectable (code_intel.mcp.surface), for installs without it.
LEGACY_TOOLS = ("query", "context", "impact", "detect_changes", "diff_impact", "dead_code", "coupling", "cypher",
                "list_features", "feature_context", "api_surface")

# One rule per question type: (candidate tool names, best first; the rule, with {tool} for the chosen name, or one by tool).
# A rule is written only when one of its tools is served, so the block never names a tool the agent cannot call.
# One question, one call: with a rule for `callers`, one for `impact` and one for `context` that all fit "who uses X", an agent asked
# all three and then searched the text, five turns where a search alone took two (32 runs with Codex, 16 changes, lab).
RULES: tuple[tuple[tuple[str, ...], str | dict[str, str]], ...] = (
    (("explain",),
     "**How does X work, what is X, explain X** (a feature, a subsystem, in any words): MUST call `{tool}` first, with the "
     "user's words for the topic, before listing, grepping or reading files. One answer has the functions it runs through, "
     "in order, with their code. Read a file only for lines that the answer says it left out."),
    (("callers", "context"),
     {"callers": "**Who calls X, where is X used, what has to change with X**: MUST call `{tool}` on X (`path:X` where you know its file), once, before you "
      "grep or edit. Its answer holds every direct user that the graph has, with its line of code, and every other line in the files that names X: "
      "no Grep for X after it, and no second tool.",
      "context": "**Who calls X, where is X used**: MUST call `{tool}` on X before grepping. Grep misses calls through `self`, "
      "`super()` and inherited or overridden methods, and it matches same-name methods of other classes."}),
    (("impact",),
     "**What a change of X reaches beyond its direct users (the callers of its callers), and which tests to run**: call "
     "`{tool}` on X, instead of following callers one grep at a time."),
    (("context",),
     "**What a symbol does and what it touches**: call `{tool}` on it for its signature, callees and types."),
    (("search", "query"),
     "**Where is behaviour Y implemented, when you do not know the name**: call `{tool}` with a short description "
     "and read the top hits."),
    (("dead_code",),
     "**Is X dead or unused**: call `{tool}`, then confirm each candidate with Grep for dynamic use (getattr, strings, "
     "entry points, plugin registration)."),
    (("detect_changes", "diff_impact"),
     "**Before committing**: call `{tool}` to see which symbols the diff touches and what depends on them."),
    (("impact",),
     "**Reviewing a change (a PR, a branch, a diff)**: never judge code outside the diff from memory. Start from "
     "code-intel's answer for the change: run `code-intel review-context <base>...HEAD --format markdown`, which "
     "lists the flags it raises, ranked, with their proof and code, and read it before judging. Then call `{tool}` "
     "on each changed symbol, depth 1-2, and read the lines it returns. Then, for each way the change could break "
     "(an invariant another reader relies on, moved logic that no longer behaves the same, ordering and retries, "
     "partial failure, caches, existing data, a past fix undone), run the query that could disprove it. Cite a "
     "path:line the graph returned for each claim about code outside the diff: a claim without one is UNVERIFIED."),
    (("sql", "cypher"),
     "**Any other structural question** (all subclasses of X, who imports module M): use `{tool}` with a read-only "
     "query over the graph."),
)


def served_tools(env: dict[str, str] | None = None) -> list[str]:
    """The tool names the server will serve with this environment."""
    try:
        from code_intel.mcp.surface import enabled_tools  # selectable surface (CODE_INTEL_TOOLS)
    except ImportError:
        return list(LEGACY_TOOLS)
    return sorted(enabled_tools(env))


def rules_block(tools: Iterable[str], db: str, grep_hook: bool = False) -> str:
    """The managed rules block (markers included) for the tools that are served."""
    on = set(tools)
    lines = [
        BLOCK_START,
        "## Code navigation: use the code-intel graph",
        "",
        f"This repository has a code graph, served by the `{SERVER_NAME}` MCP server (in Claude Code the tools are "
        f"`mcp__{SERVER_NAME}__<tool>`). One call answers a structural question that takes many greps, and its "
        "results carry file paths and line numbers: open a file only for what the answer does not show.",
        "",
    ]
    for cands, text in RULES:
        tool = next((c for c in cands if c in on), None)
        if tool:
            lines.append("- " + (text if isinstance(text, str) else text[tool]).format(tool=tool))
    if grep_hook:
        lines.append(HOOK_RULE)
    lines += [
        "- If a result names something that it lacks (a file that is not in the graph yet, callers farther than the depth you asked "
        "for), look up that alone.",
        "- For literal text (an error message, a string constant, a config key, a file name), plain Grep is right: "
        "the graph adds nothing there.",
        "- The server compares the graph with the files at each question, also with edits that are not committed: never rebuild it, "
        "unless an answer ends with a line that a changed file is not in it yet.",
        BLOCK_END,
    ]
    block = "\n".join(lines) + "\n"
    if block.count("\n") > MAX_BLOCK_LINES:
        raise ValueError(f"rules block is {block.count(chr(10))} lines (max {MAX_BLOCK_LINES})")
    return block


HOOK_SETTINGS = Path(".claude") / "settings.local.json"
HOOK_RULE = ("- Grep results in this repository come with code-intel annotations (the symbol each hit is in, the callee "
             "each call resolves to, resolved callers of names in the pattern). They come from the same graph: use them "
             "instead of re-reading files to find out which method a call reaches.")


def hook_command(python: str, index_ref: str, inside_repo: bool) -> str:
    """The hook's shell command. ``-I -S``: isolated, no site-packages; the hook is standard library only."""
    from code_intel.agent import grep_hook

    script = str(Path(grep_hook.__file__).resolve())
    idx = f'"$CLAUDE_PROJECT_DIR/{index_ref}"' if inside_repo else shlex.quote(index_ref)
    return f"{shlex.quote(python)} -I -S {shlex.quote(script)} --index {idx}"


def _is_our_hook(h: object) -> bool:
    c = h.get("command", "") if isinstance(h, dict) else ""
    return isinstance(c, str) and "grep_hook.py" in c and "--index" in c


def apply_claude_hook(path: Path, command: str | None, dry_run: bool) -> Change:
    """Set (or with ``command=None`` remove) our PostToolUse Grep hook; every other setting and hook is kept."""
    data: dict = {}
    exists = path.exists()
    if exists:
        try:
            data = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError as e:
            return Change(path, "refused", f"not valid JSON ({e.msg}, line {e.lineno}); fix or remove it first")
        if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
            return Change(path, "refused", "not a settings object with a 'hooks' object")
    hooks = dict(data.get("hooks") or {})
    groups = hooks.get("PostToolUse") or []
    ours = [(g, h) for g in groups if isinstance(g, dict) for h in (g.get("hooks") or []) if _is_our_hook(h)]
    if command is not None and len(ours) == 1 and ours[0][1].get("command") == command and \
            ours[0][0].get("matcher") == "Grep":
        return Change(path, "unchanged")
    if command is None and not ours:
        return Change(path, "absent")
    kept = []
    for g in groups:
        if isinstance(g, dict) and any(_is_our_hook(h) for h in g.get("hooks") or []):
            rest = [h for h in g["hooks"] if not _is_our_hook(h)]
            if rest:
                kept.append({**g, "hooks": rest})
        else:
            kept.append(g)
    if command is not None:
        kept.append({"matcher": "Grep", "hooks": [{"type": "command", "command": command, "timeout": 10}]})
    if kept:
        hooks["PostToolUse"] = kept
    else:
        hooks.pop("PostToolUse", None)
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    if command is None and not data:
        if not dry_run:
            path.unlink()
        return Change(path, "removed", "the file held only the code-intel hook")
    _write(path, json.dumps(data, indent=2) + "\n", dry_run)
    if command is None:
        return Change(path, "removed", "PostToolUse Grep hook")
    return Change(path, "updated" if exists else "created", "PostToolUse Grep hook")


def server_entry(python: str, db: str, tools: str | None = None) -> dict:
    """The stdio server definition. ``-P`` keeps the project directory off ``sys.path``, so a repository that has
    its own ``code_intel/`` package (or any package the server imports) cannot shadow the installed one. *tools*
    (``CODE_INTEL_TOOLS``) is written into the entry: the agent starts the server, so a value in the shell that ran
    setup would not reach it."""
    return {"command": python, "args": ["-P", "-m", "code_intel.mcp.server", "--db", db], "env": {ENV_TOOLS: tools} if tools else {}}


@dataclass
class Change:
    path: Path
    action: str  # created | updated | unchanged | removed | absent | refused
    detail: str = ""

    def line(self, root: Path) -> str:
        try:
            shown = self.path.relative_to(root)
        except ValueError:
            shown = self.path
        return f"{self.action:9s} {shown}" + (f"  ({self.detail})" if self.detail else "")


def _write(path: Path, text: str, dry_run: bool, encoding: str | None = None) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    umask = os.umask(0)
    os.umask(umask)
    mode = 0o666 & ~umask
    if path.exists():  # behind a link the file is somebody else's: its mode can keep this one closed, never open it
        mode = path.stat().st_mode & (mode if path.is_symlink() else 0o777)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w", encoding=encoding) as fh:
        fh.write(text)
    os.chmod(tmp, mode)  # mkstemp makes 0600; keep the file's mode (or the umask default for a new file)
    os.replace(tmp, path)


def leads_out(root: Path, folder: str) -> Path | None:
    """Where *folder*, a name given relative to the repository *root*, leads when a link takes it out of there; else None. A
    folder that the name itself puts outside (``../notes``) or an absolute one is the user's own choice."""
    asked, there = Path(os.path.normpath(root / folder)), (root / folder).resolve()  # "link/.." is not where the link stands
    inside = not Path(folder).is_absolute() and asked.is_relative_to(root)
    return there if inside and not there.is_relative_to(root.resolve()) else None


def _splice(old: str, start: str, end: str, block: str | None) -> str:
    """Replace the managed block (or append it, or with ``block=None`` remove it); text outside is untouched."""
    i, j = old.find(start), old.find(end)
    if i != -1 and j != -1 and j > i:
        j += len(end)
        if j < len(old) and old[j] == "\n":
            j += 1
        before, after = old[:i], old[j:]
        if block is None:
            return (before.rstrip("\n") + "\n" + after.lstrip("\n")) if before.strip() else after.lstrip("\n")
        return before + block + after
    if block is None:
        return old
    if not old.strip():
        return block
    return old.rstrip("\n") + "\n\n" + block


def apply_text_block(path: Path, block: str | None, dry_run: bool, start: str = BLOCK_START,
                     end: str = BLOCK_END, header: str = "", around: Callable[[str], str] = str) -> Change:
    """Put the block into the file, or take it out. *around*: what is to change in the text beside it, too."""
    exists = path.exists()
    old = path.read_text() if exists else ""
    if block is None and not exists:
        return Change(path, "absent")
    new = around(_splice(old, start, end, block))
    if exists and new == old:
        return Change(path, "unchanged" if block is not None else "absent")
    if block is None and new.strip() in ("", header.strip()):
        if not dry_run:
            path.unlink()
        return Change(path, "removed", "the file held only the managed block")
    if not exists and header:
        new = header + new
    _write(path, new, dry_run)
    return Change(path, ("updated" if exists else "created") if block is not None else "removed")


def apply_json_server(path: Path, entry: dict | None, dry_run: bool, with_type: bool) -> Change:
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError as e:
            return Change(path, "refused", f"not valid JSON ({e.msg}, line {e.lineno}); fix or remove it first")
        if not isinstance(data, dict):
            return Change(path, "refused", "top level is not a JSON object")
    servers = data.setdefault("mcpServers", {})
    if entry is None:
        if SERVER_NAME not in servers:
            return Change(path, "absent")
        del servers[SERVER_NAME]
        if not servers and set(data) == {"mcpServers"}:
            if not dry_run:
                path.unlink()
            return Change(path, "removed", "no other servers were configured")
        _write(path, json.dumps(data, indent=2) + "\n", dry_run)
        return Change(path, "removed", f"server {SERVER_NAME!r}")
    want = ({"type": "stdio"} if with_type else {}) | entry
    if servers.get(SERVER_NAME) == want:
        return Change(path, "unchanged")
    existed = path.exists()
    servers[SERVER_NAME] = want
    _write(path, json.dumps(data, indent=2) + "\n", dry_run)
    others = sorted(k for k in servers if k != SERVER_NAME)
    return Change(path, "updated" if existed else "created", f"other servers kept: {', '.join(others)}" if others else "")


def _toml_str(s: str) -> str:
    return json.dumps(s)  # a JSON string is a valid TOML basic string


def _toml(value: Any) -> str:
    if isinstance(value, Mapping):
        return "{ " + ", ".join(f"{_toml_key(key)} = {_toml(each)}" for key, each in value.items()) + " }"
    if isinstance(value, list):
        return f"[{', '.join(map(_toml, value))}]"
    return json.dumps(value) if isinstance(value, str | bool | int | float) else str(value)  # a date is written as it is


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[\w-]+", key, re.ASCII) else _toml_str(key)


#: How much of the long answers Codex is to pass on, by tool: without that 10,000 tokens. A token is four bytes to Codex, and no character
#: has more.
OUTPUT_LIMIT, LIMITS = "output_token_limit", dict(LONG_ANSWERS)
_OURS = "# code-intel"  # behind a limit that setup wrote into a table of the user's: one without it is the user's own


def codex_block(entry: dict, own: Mapping[str, Any] | None = None, elsewhere: Collection[str] = (), *, is_whole: bool = True) -> str:
    """The server and :data:`LIMITS`. *own*: what stands in the block today; Codex writes there that the user always allows a tool, and that
    stays. The tools of *elsewhere* have a table in the file already (:func:`_with_limits`), and TOML knows no second one. *is_whole*: Codex
    passes on the whole of a long answer, so the server may give it."""
    own = own or {}
    server = {"command": entry["command"], "args": entry["args"], "env": entry["env"] | ({ENV_LONG_ANSWERS: "1"} if is_whole else {})}
    if not server["env"]:
        del server["env"]
    server |= {key: value for key, value in own.items() if key not in ("command", "args", "env", "tools")}
    tools = {tool: dict(table) for tool, table in own.get("tools", {}).items()}
    for tool, limit in LIMITS.items():
        if tool not in elsewhere:
            tools.setdefault(tool, {})[OUTPUT_LIMIT] = limit
    lines = [TOML_START, f"[mcp_servers.{SERVER_NAME}]", *(f"{_toml_key(key)} = {_toml(value)}" for key, value in server.items())]
    for tool, table in tools.items():
        lines += [f"[mcp_servers.{SERVER_NAME}.tools.{_toml_key(tool)}]", *(f"{_toml_key(key)} = {_toml(value)}" for key, value in table.items())]
    return "\n".join([*lines, TOML_END, ""])


def _own_table(text: str) -> dict[str, Any]:
    """What a text says of our server."""
    return tomllib.loads(text).get("mcp_servers", {}).get(SERVER_NAME, {})


def _with_limits(text: str, limits: Mapping[str, int]) -> str:
    """The text with *limits* in the tables that our tools have outside the block, but where the user has set one; without any, as it was
    before setup."""
    lines = [line for line in text.splitlines(keepends=True) if not re.fullmatch(rf"{OUTPUT_LIMIT} = \d+  {_OURS}\n", line)]
    said = _own_table(_splice("".join(lines), TOML_START, TOML_END, None)).get("tools", {})
    out: list[str] = []
    is_ours = False
    for line in lines:
        is_ours = (is_ours or line.startswith(TOML_START)) and not line.startswith(TOML_END)
        out.append(line)
        if not is_ours and (heading := re.match(r"\s*(\[[^\[\]]+\])\s*(?:#.*)?$", line)):
            tool = next(iter(_own_table(heading[1]).get("tools", {})), "")
            if tool in limits and OUTPUT_LIMIT not in said.get(tool, {}):
                out[-1] = f"{line.rstrip(chr(10))}\n"
                out.append(f"{OUTPUT_LIMIT} = {limits[tool]}  {_OURS}\n")
    return "".join(out)


def apply_codex(path: Path, entry: dict | None, dry_run: bool) -> Change:
    old = path.read_text() if path.exists() else ""
    if old:
        try:
            tomllib.loads(old)
        except tomllib.TOMLDecodeError as e:
            return Change(path, "refused", f"not valid TOML ({e}); fix or remove it first")
        outside = _splice(old, TOML_START, TOML_END, None)
        if f"[mcp_servers.{SERVER_NAME}]" in outside:
            return Change(path, "refused", f"[mcp_servers.{SERVER_NAME}] is already defined outside the managed block")
    else:
        outside = ""
    elsewhere = _own_table(outside).get("tools", {})
    limits = LIMITS if entry is not None else {}
    own = _own_table(old[old.find(TOML_START) : old.find(TOML_END)])
    block = codex_block(entry, own, elsewhere) if entry is not None else None
    try:  # never write a config Codex cannot read
        tools = _own_table(_with_limits(_splice(old, TOML_START, TOML_END, block), limits)).get("tools", {})
        if entry is not None and any(tools.get(tool, {}).get(OUTPUT_LIMIT, 0) < limit for tool, limit in limits.items()):
            block = codex_block(entry, own, elsewhere, is_whole=False)  # the user has set less, or in a way that has no room for ours
    except tomllib.TOMLDecodeError as e:
        return Change(path, "refused", f"it says something of [mcp_servers.{SERVER_NAME}] outside the managed block ({e}); move that into a table of its own")
    return apply_text_block(path, block, dry_run, TOML_START, TOML_END, around=lambda text: _with_limits(text, limits))


CURSOR_HEADER = ("---\ndescription: When to use the code-intel graph tools instead of grep\nalwaysApply: true\n"
                 "---\n\n")


def _setup_hook(repo: Path, db: str, python: str, dry_run: bool, remove: bool) -> list[Change]:
    from code_intel.agent.grep_index import build_index, default_index, graph_pickle, index_is_fresh
    from code_intel.freshness.revisions import LinkedState, refuse_links, state_of
    from code_intel.graph import UnreadableGraph

    named = Path(db) if Path(db).is_absolute() else repo / db
    db_abs = named.resolve()
    index = default_index(db_abs)
    linked = ""
    try:
        refuse_links(state_of(named))
    except LinkedState as exc:
        linked = str(exc)
    settings = repo / HOOK_SETTINGS
    if remove:
        out = [apply_claude_hook(settings, None, dry_run)]
        if index.exists():
            if not dry_run and not linked:
                index.unlink()
                index.with_suffix(".refreshing").unlink(missing_ok=True)
            out.append(Change(index, "unchanged", linked) if linked else Change(index, "removed", "grep-hook index"))
        return out
    if not graph_pickle(db_abs).exists():  # in graphs/<CURRENT rev>/ once builds publish revisions
        return [Change(settings, "refused", f"no graph at {db_abs}: run `code-intel build` first, then setup again")]
    out = []
    if index_is_fresh(index, db_abs):
        out.append(Change(index, "unchanged", "grep-hook index"))
    elif linked:
        return [Change(settings, "refused", linked)]
    else:
        existed = index.exists()
        if not dry_run:
            try:
                info = build_index(db_abs, repo, index)
            except UnreadableGraph as exc:
                return [Change(settings, "refused", f"the stored graph cannot be read ({exc}): run `code-intel build`, then setup again")]
            detail = f"grep-hook index: {info['defs']} defs, {info['calls']} calls, {info['build_s']} s"
        else:
            detail = "grep-hook index"
        out.append(Change(index, "updated" if existed else "created", detail))
    inside = index.is_relative_to(repo)
    ref = str(index.relative_to(repo)) if inside else str(index)
    out.append(apply_claude_hook(settings, hook_command(python, ref, inside), dry_run))
    return out


def run_setup(repo: Path, db: str, agents: Iterable[str], python: str | None = None, dry_run: bool = False,
              remove: bool = False, env: dict[str, str] | None = None, grep_hook: bool = False,
              no_mcp: bool = False, tools: str | None = None) -> tuple[list[Change], str]:
    """Apply (or with ``remove`` undo) the setup in ``repo``. Returns the changes and the rules block.

    ``grep_hook`` adds the Claude Code Grep hook (``--remove`` always takes it out). ``no_mcp`` leaves the MCP
    registrations and the rules blocks untouched. ``tools`` is the server's ``CODE_INTEL_TOOLS``, written into every
    registration; the rules then name the tools it serves."""
    repo = repo.resolve()
    agents = [a.strip().lower() for a in agents if a.strip()]
    bad = [a for a in agents if a not in AGENTS]
    if bad:
        raise ValueError(f"unknown agents {bad} (known: {', '.join(AGENTS)})")
    # The agents start the server in the repository root. A graph inside the repo is written relative to it, so the
    # config works from any checkout; one outside is written absolute.
    dbp = Path(db)
    db_ref = db
    if dbp.is_absolute() and dbp.resolve().is_relative_to(repo):
        db_ref = str(dbp.resolve().relative_to(repo))
    if grep_hook and "claude" not in agents:
        raise ValueError("--grep-hook is a Claude Code hook: include claude in --agents")
    if no_mcp and not grep_hook and not remove:
        raise ValueError("--no-mcp with nothing else to set up: add --grep-hook")
    entry = None if remove else server_entry(python or sys.executable, db_ref, tools)
    block = None if remove else rules_block(served_tools({ENV_TOOLS: tools} if tools else env), db_ref, grep_hook=grep_hook)
    changes: list[Change] = []
    if no_mcp:
        agents = []  # MCP registrations and rules untouched
    if "claude" in agents:
        changes.append(apply_json_server(repo / ".mcp.json", entry, dry_run, with_type=True))
        changes.append(apply_text_block(repo / "CLAUDE.md", block, dry_run))
    if "codex" in agents:
        changes.append(apply_codex(repo / ".codex" / "config.toml", entry, dry_run))
        changes.append(apply_text_block(repo / "AGENTS.md", block, dry_run))
    if "cursor" in agents:
        changes.append(apply_json_server(repo / ".cursor" / "mcp.json", entry, dry_run, with_type=False))
        changes.append(apply_text_block(repo / ".cursor" / "rules" / "code-intel.mdc", block, dry_run,
                                        header=CURSOR_HEADER))
    if grep_hook or (remove and ("claude" in agents or no_mcp)):
        changes += _setup_hook(repo, db, python or sys.executable, dry_run, remove)
    if remove and not dry_run:  # folders setup created and that are now empty
        for d in (repo / ".codex", repo / ".cursor" / "rules", repo / ".cursor", repo / ".claude"):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    return changes, block or ""
