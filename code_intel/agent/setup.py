"""``code-intel setup``: connect a repository's graph to coding agents in one step.

For each agent it registers the code-intel MCP server (stdio) in the project's config, and writes a short managed
block into the file that agent always loads, which points to the server and its rules (``code_intel/agent/rules.py``).

| agent | MCP server registration | rules block |
|---|---|---|
| Claude Code | ``.mcp.json`` | ``CLAUDE.md`` |
| Codex | ``.codex/config.toml`` (Codex reads it for trusted projects) | ``AGENTS.md`` |
| Cursor | ``.cursor/mcp.json`` | ``.cursor/rules/code-intel.mdc`` |

``--grep-hook`` (opt-in, Claude Code only) adds a PostToolUse hook in ``.claude/settings.local.json``. After every
Grep or matching Bash search it adds the graph's view of the hits to the agent's context: the symbol each hit is in, the callee each call
resolves to, and the resolved callers of an identifier in the pattern. It reaches agents through the tool they
already use (``code_intel/agent/grep_hook.py``). The file is the personal settings file, because the command holds
this machine's interpreter and install paths. ``--no-mcp`` leaves the MCP registration and the rules alone, so with
``--grep-hook`` only the hook is set up.

Why the rules block: agents default to grep. A tool the agent never calls adds nothing and still costs its definition
tokens on every request. In our agent A/B runs, a connected server was never called, even with a steering note in
the system prompt. Short trigger rules in the context, which the server gives in its instructions, aim the agent at the graph exactly for the structural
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

from code_intel.agent.hook_settings import HOOK_SETTINGS, is_our_hook
from code_intel.agent.rules import RULES
from code_intel.mcp.surface import ENV_LONG_ANSWERS, LONG_ANSWERS, enabled_tools

ENV_TOOLS = "CODE_INTEL_TOOLS"  # the server reads its tool groups from this variable
SERVER_NAME = "codeintel"  # Claude Code shows the tools as mcp__codeintel__<tool>
BLOCK_START = "<!-- code-intel:start -->"
BLOCK_END = "<!-- code-intel:end -->"
TOML_START = "# code-intel:start (managed by `code-intel setup`; rewritten on every run)"
TOML_END = "# code-intel:end"
AGENTS = ("claude", "codex", "cursor")


def rules_block(grep_hook: bool = False, tools: str | None = None) -> str:
    """The managed block (markers included). It stays in the project as it was written, whatever is installed later, so it says only what does
    not get old, and where the rules are. A subagent of Claude Code reads this block and gets no instructions of a server.
    ``tools``: the server's ``CODE_INTEL_TOOLS``, where the project sets it."""
    command = f"code-intel rules --tools {shlex.quote(tools)}" if tools else "code-intel rules"
    lines = [
        BLOCK_START,
        "## Code navigation: use the code-intel graph",
        "",
        f"This repository has a code graph, served by the `{SERVER_NAME}` MCP server (in Claude Code the tools are "
        f"`mcp__{SERVER_NAME}__<tool>`). Ask it before you grep or read files: how something works, who uses it, what a change breaks.",
        "",
        f"Which tool answers what, the server says in its instructions. Only if you see none of `{SERVER_NAME}`, as in a subagent: run "
        f"`{command}` once and follow it.",
        *([HOOK_RULE] if grep_hook else []),
        BLOCK_END,
    ]
    return "\n".join(lines) + "\n"


HOOK_RULE = ("- Grep results in this repository come with code-intel annotations (the symbol each hit is in, the callee "
             "each call resolves to, resolved callers of names in the pattern). They come from the same graph: use them "
             "instead of re-reading files to find out which method a call reaches.")


def hook_command(python: str, index_ref: str, inside_repo: bool) -> str:
    """The hook's shell command. ``-I -S``: isolated, no site-packages; the hook is standard library only."""
    from code_intel.agent import grep_hook

    script = str(Path(grep_hook.__file__).resolve())
    idx = f'"$CLAUDE_PROJECT_DIR/{index_ref}"' if inside_repo else shlex.quote(index_ref)
    return f"{shlex.quote(python)} -I -S {shlex.quote(script)} --index {idx}"


def _handlers(command: str) -> list[dict]:
    grep = {"type": "command", "command": command, "timeout": 10}
    shell = [
        {**grep, "if": f"Bash({program} *)", "command": f"{command} --search {name}"}
        for name, program in (
            ("rg", "rg"), ("grep", "grep"), ("git", "git grep"), ("git-C", "git -C * grep"),
            ("/usr/bin/grep", "/usr/bin/grep"), ("egrep", "egrep"), ("fgrep", "fgrep"),
        )
    ]
    return [{"matcher": "Grep", "hooks": [grep]}, {"matcher": "Bash", "hooks": shell}]


def apply_claude_hook(path: Path, command: str | None, dry_run: bool) -> Change:
    """Set (or with ``command=None`` remove) our Grep and Bash hooks. Keep every other setting and hook."""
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
    ours = [(g, h) for g in groups if isinstance(g, dict) for h in (g.get("hooks") or []) if is_our_hook(h)]
    wanted = _handlers(command) if command is not None else []
    if command is not None and [(g.get("matcher"), h) for g, h in ours] == [(g["matcher"], h) for g in wanted for h in g["hooks"]]:
        return Change(path, "unchanged")
    if command is None and not ours:
        return Change(path, "absent")
    kept = []
    for g in groups:
        if isinstance(g, dict) and any(is_our_hook(h) for h in g.get("hooks") or []):
            rest = [h for h in g["hooks"] if not is_our_hook(h)]
            if rest:
                kept.append({**g, "hooks": rest})
        else:
            kept.append(g)
    kept.extend(wanted)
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
    action: str  # created | updated | unchanged | removed | absent | refused | left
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


#: The line of a fence, and what stands behind it: one with nothing there can close another. Code in a line is no fence (CommonMark, "Fenced
#: code blocks").
_FENCE = re.compile(r"^ {0,3}(?:(`{3,})([^`\n]*)|(~{3,})([^\n]*))$", re.MULTILINE)


def _examples(text: str, *, nested: bool) -> list[tuple[int, int]]:
    """What the user shows, each from its fence to the one that closes it. *nested*: a fence in it that says a language has an end of its own,
    as people write it; to CommonMark the first end closes the outer one. A fence without an end shows nothing: so what `setup` writes at the
    end of a file is always found again."""
    fences = [(mark.start(), mark[1] or mark[3], (mark[2] or mark[4] or "").strip()) for mark in _FENCE.finditer(text)]
    found, at = [], 0
    while at < len(fences):
        first, opened, _ = fences[at]
        depth = 1
        for later in range(at + 1, len(fences)):
            last, fence, language = fences[later]
            if fence.startswith(opened):
                depth += -1 if not language else nested
            if not depth:
                found.append((first, last))
                at = later
                break
        at += 1
    return found


def _blocks(text: str, start: str, end: str, *, or_unclear: bool = False) -> list[tuple[int, int]]:
    """Where the managed block stands, from its first mark to behind the line of its last; more than one, as a merge of two branches can leave
    them. A mark begins a line: a sentence can quote one, and an example can show the block, indented as code is, or in a fence by either way
    to read them (TOML has neither). *or_unclear*: also those that only one of the two ways calls an example. A first mark that lost its last
    one is the user's text by now."""
    shown = all if or_unclear else any
    is_markdown = start != TOML_START
    readings = [_examples(text, nested=nested) for nested in (False, True)] if is_markdown else [[]]
    before = r"^\ufeff? {0,3}" if is_markdown else r"^\ufeff?[ \t]*"
    found: list[tuple[int, int]] = []
    begins = None
    for mark in re.finditer(rf"{before}(?:({re.escape(start)})[ \t\r]*$|{re.escape(end)}(?:[ \t\r]*\n)?)", text, re.MULTILINE):
        if shown(any(first < mark.start() < last for first, last in examples) for examples in readings):
            begins = None  # no block of ours holds an example
        elif mark[1]:
            begins = mark.start(1)
        elif begins is not None:
            found.append((begins, mark.end()))
            begins = None
    return found


def _splice(old: str, start: str, end: str, block: str | None) -> str:
    """Replace the managed block (or append it, or with ``block=None`` remove it); text outside is untouched. Of two one stays."""
    if blocks := _blocks(old, start, end):
        for first, last in reversed(blocks[1:]):
            old = old[: old.rfind("\n", 0, first) + 1] + old[last:]
        before, after = old[: blocks[0][0]], old[blocks[0][1] :]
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
    old = _text(path) if exists else ""
    windows = 0 < old.count("\n") == old.count("\r\n")  # a file with the line ends of Windows keeps them
    if windows:
        old = old.replace("\r\n", "\n")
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
    _write(path, new.replace("\n", "\r\n") if windows else new, dry_run)
    return Change(path, ("updated" if exists else "created") if block is not None else "removed")


def _text(path: Path) -> str:
    with path.open(newline="") as file:  # with the line ends that it has
        return file.read()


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
    lines = [line for line in text.splitlines(keepends=True) if not re.fullmatch(rf"[ \t]*{OUTPUT_LIMIT} = \d+  {_OURS}\n", line)]
    said = _own_table(_splice("".join(lines), TOML_START, TOML_END, None)).get("tools", {})
    out: list[str] = []
    is_ours = False
    for line in lines:
        is_ours = (is_ours or line.lstrip().startswith(TOML_START)) and not line.lstrip().startswith(TOML_END)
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
    own = _own_table("".join(old[slice(*block)] for block in _blocks(old, TOML_START, TOML_END)[:1]))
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


def renew(repo: Path, dry_run: bool = False) -> list[Change]:
    """Write what an earlier version left in the project as this one writes it: our blocks and skills that are there, and no other ones. For
    commands that a person runs. A question or a server writes nothing into a project. A build is not asked to change CLAUDE.md, so here no
    block goes. An old one that may be an example of the user's stays and is named."""
    from code_intel.skills import install as skills  # it is built on this module

    kinds = (BLOCK_START, BLOCK_END, _renewed), (skills.BLOCK_START, skills.BLOCK_END, lambda _old: skills.index_block(skills.pack()))
    changes = []
    for name in ("CLAUDE.md", "AGENTS.md", ".cursor/rules/code-intel.mdc"):  # where setup writes a block
        path = repo / name
        if leads_out(repo, name) is not None or path.is_symlink() or not path.is_file():
            continue
        try:
            old = text = _text(path)
            is_unclear = False
            for start, end, write in kinds:
                for first, last in reversed(_blocks(text, start, end)):
                    text = text[:first] + _as_now(text[first:last], write) + text[last:]
                blocks = (text[slice(*block)] for block in _blocks(text, start, end, or_unclear=True))
                is_unclear = is_unclear or any(_as_now(block, write) != block for block in blocks)
            if text != old:
                refuse_read_only(path)
                _write(path, text, dry_run)
                changes.append(Change(path, "updated"))
            if is_unclear:
                changes.append(Change(path, "left", "an old block among code fences: if it is no example of yours, move it out of them, and a build renews it"))
        except (OSError, ValueError) as exc:  # the graph is built all the same
            changes.append(Change(path, "refused", str(exc)))
    return [*changes, *skills.renew_files(repo, dry_run)]


def _as_now(block: str, write: Callable[[str], str]) -> str:
    now = write(block) if block.endswith("\n") else write(block).rstrip("\n")
    return now.replace("\n", "\r\n") if "\r\n" in block else now


def refuse_read_only(path: Path) -> None:
    if not os.access(path, os.W_OK):
        raise PermissionError("it is read-only")


def _renewed(block: str) -> str:
    """The *block* as this version writes it, with the options that it was written with. They are read from the block alone: the settings
    beside it are often not in git, and a build in each checkout would write another one."""
    if "`code-intel rules" in block:
        said = re.search(r"`code-intel rules --tools ([^`]+)`", block)
        tools = " ".join(shlex.split(said[1])) or None if said else None
    else:  # it holds the rules themselves, each with the name of a tool that is served; before there was a choice (and `callers`), all were
        named = {tool for tools, _ in RULES for tool in tools if f"`{tool}`" in block and "`callers`" in block}
        more = sorted(named & enabled_tools({ENV_TOOLS: "all"}) - enabled_tools({}))
        tools = ",".join(["core", *more]) if more else None
    return rules_block(HOOK_RULE.partition(" (")[0] in block, tools)


def _setup_hook(repo: Path, db: str, python: str, dry_run: bool, remove: bool) -> list[Change]:
    from code_intel.agent.grep_index import build_index, default_index, index_is_fresh
    from code_intel.db import UnreadableDatabase
    from code_intel.freshness.revisions import LinkedState, refuse_links, resolve_graph, state_of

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
    if not resolve_graph(db_abs).exists():  # in graphs/<CURRENT rev>/ once builds publish revisions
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
            except UnreadableDatabase as exc:
                return [Change(settings, "refused", str(exc))]
            detail = f"grep-hook index: {info['defs']} defs, {info['calls']} calls, {info['build_s']} s"
        else:
            detail = "grep-hook index"
        out.append(Change(index, "updated" if existed else "created", detail))
    inside = index.is_relative_to(repo)
    ref = str(index.relative_to(repo)) if inside else str(index)
    out.append(apply_claude_hook(settings, hook_command(python, ref, inside), dry_run))
    return out


def run_setup(repo: Path, db: str, agents: Iterable[str], python: str | None = None, dry_run: bool = False,
              remove: bool = False, grep_hook: bool = False,
              no_mcp: bool = False, tools: str | None = None) -> tuple[list[Change], str]:
    """Apply (or with ``remove`` undo) the setup in ``repo``. Returns the changes and the rules block.

    ``grep_hook`` adds the Claude Code Grep hook (``--remove`` always takes it out). ``no_mcp`` leaves the MCP
    registrations and the rules blocks untouched. ``tools`` is the server's ``CODE_INTEL_TOOLS``, written into every
    registration; ``code-intel rules`` is then named with them."""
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
    block = None if remove else rules_block(grep_hook, tools)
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
