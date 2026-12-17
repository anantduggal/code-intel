"""Which model answers the review, and how it is called: the Anthropic API, or the Claude CLI.

``pick("auto")`` takes the API when ``ANTHROPIC_API_KEY`` is set and the SDK is installed, else the ``claude`` CLI
when it is on PATH. With neither, it raises :class:`NoBackend` with what to do: a review never falls back to
code-intel's checks alone without saying so (``--no-model`` asks for that).

The CLI runs one turn, with no tools and nothing from the machine's setup: no CLAUDE.md from the folders above (a
shared workspace's rules would change what the model is asked), no auto-memory, project settings only, no MCP
servers and no saved session. That is the recipe verified on the shared devbox.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from importlib.util import find_spec

Complete = Callable[[str, str], str]  # (prompt, model) -> the model's text

#: no CLAUDE.md, no auto-memory, and no git status of a repository the work folder may sit in (it reached prompts)
ISOLATION_ENV = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1"}
CLI_TIMEOUT = 900  # seconds for one answer


class NoBackend(RuntimeError):
    """No model can answer: the reason says how to get one, or to pass ``--no-model``."""


def pick(name: str) -> tuple[str, Complete]:
    """``(backend name, complete)`` for ``auto``, ``api`` or ``claude``."""
    api = bool(os.environ.get("ANTHROPIC_API_KEY")) and find_spec("anthropic") is not None
    cli = shutil.which("claude") is not None
    if name == "api" or (name == "auto" and api):
        if not api:
            raise NoBackend("the api backend needs ANTHROPIC_API_KEY and the anthropic package (code-intel[synthesis])")
        return "api", api_complete
    if name == "claude" or (name == "auto" and cli):
        if not cli:
            raise NoBackend("the claude backend needs the claude CLI on PATH")
        return "claude", claude_complete
    raise NoBackend("no model backend: set ANTHROPIC_API_KEY, or install the claude CLI; --no-model runs code-intel's checks alone")


def api_complete(prompt: str, model: str) -> str:
    from code_intel.extras import require

    sdk = require("synthesis", "anthropic")
    msg = sdk.Anthropic().messages.create(model=model, max_tokens=8000, messages=[{"role": "user", "content": prompt}])
    return "".join(getattr(b, "text", "") for b in msg.content)


def claude_complete(prompt: str, model: str) -> str:
    """One answer from the ``claude`` CLI, isolated as the module docstring says. Raises on any failure."""
    argv = [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        model,
        "--max-turns",
        "1",
        "--tools",
        "",
        "--setting-sources",
        "project",
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": {}}),
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
    ]
    with tempfile.TemporaryDirectory(prefix="code-intel-review-model-") as work:
        proc = subprocess.run(
            argv, input=prompt, cwd=work, capture_output=True, text=True, timeout=CLI_TIMEOUT, env=os.environ | ISOLATION_ENV, check=False
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}") from None
    if data.get("is_error"):
        raise RuntimeError(f"claude CLI: {str(data.get('result'))[:300]}")
    return str(data.get("result", ""))


# -- stage 4: the other model family checks the candidates (code_intel.review.crosscheck) ------------------------------

CODEX_MODEL = "gpt-6.3-astra"


def checker(name: str) -> tuple[str, Complete, str] | None:
    """``(backend, complete, model)`` of the other family for stage 4, or None when there is none (``auto`` without
    the codex CLI, or ``none``). The review says so in that case; it never claims a check that did not run."""
    if name == "none":
        return None
    if shutil.which("codex") is None:
        if name == "codex":
            raise NoBackend("the codex checker needs the codex CLI on PATH; --checker none skips stage 4")
        return None
    return "codex", codex_complete, CODEX_MODEL


def codex_complete(prompt: str, model: str) -> str:
    """One answer from ``codex exec``: read-only, no memories, no session, no AGENTS.md from the folders above (the
    recipe verified on the shared devbox). Raises on any failure."""
    argv = [
        "codex",
        "exec",
        "-m",
        model,
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "--disable",
        "memories",
        "-c",
        "project_doc_max_bytes=0",
        "-o",
        "answer.txt",
        "-",
    ]
    with tempfile.TemporaryDirectory(prefix="code-intel-review-check-") as work:
        proc = subprocess.run(argv, input=prompt, cwd=work, capture_output=True, text=True, timeout=CLI_TIMEOUT, check=False)
        answer = os.path.join(work, "answer.txt")
        text = open(answer).read() if os.path.exists(answer) else ""
    if not text:
        raise RuntimeError(f"codex exec rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}")
    return text
