"""Which model answers the review, and how it is called: the Anthropic API, or the Claude CLI.

``pick("auto")`` takes the API when ``ANTHROPIC_API_KEY`` is set and the SDK is installed, else the ``claude`` CLI
when it is on PATH. With neither, it raises :class:`NoBackend` with what to do: a review never falls back to
code-intel's checks alone without saying so (``--no-model`` asks for that).

The CLI runs one turn, with no tools and nothing from the machine's setup: no CLAUDE.md from the folders above (a
shared workspace's rules would change what the model is asked), no auto-memory, no MCP servers and no saved session.
It runs ``--restricted``: no user, project or local settings file is loaded, so neither the machine's settings nor a
reviewed repository's own ``.claude`` settings and hooks can change or act on the run, and the file tools stay inside
the working folder. ``--restricted`` needs claude CLI 2.1.248 or later; an older CLI fails the review with its error.

``claude-agent`` (:func:`agent_complete`) keeps that recipe but lets the model read: it works in an export of the
change's head with read-only tools, for up to :data:`AGENT_TURNS` turns. It is slower and costs more; it is for
following callers and callees the prompt does not show. Restricted mode is what keeps its reads inside the export,
and keeps the exported repository's settings and hooks from running.
"""

from __future__ import annotations

import functools
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard
from urllib.parse import quote, urlsplit

from code_intel.extras import EXTRA_PACKAGES, how_to_add
from code_intel.review import folder_tools
from code_intel.review.children import Children, current
from code_intel.review.latency import heard
from code_intel.review.price import Reply, Use, counted, today, what_a_speed_costs
from code_intel.review.scratch import ScratchDir, scratch_folder, stop_waits

if TYPE_CHECKING:
    from code_intel.review.graph_tools import GraphTools

Complete = Callable[[str, str], str]  # (prompt, model) -> the model's text

#: no CLAUDE.md, no auto-memory, and no git status of a repository the work folder may sit in (it reached prompts);
#: and no traffic but the model call itself: without the last key one review call also posted the CLI's own logs and
#: telemetry, and code-intel sends no telemetry by default
ISOLATION_ENV = {
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}
#: The CLI writes each prompt to a cache: with an API key for five minutes, at 1.25 times the input price, with a claude.ai login for an
#: hour, at twice that price (https://code.claude.com/docs/en/prompt-caching). No later call has the prompt of a call with one turn, so
#: nothing reads what it would write; more turns follow each other in seconds, so five minutes are enough for them.
ONE_TURN_ENV = {"DISABLE_PROMPT_CACHING": "1"}
MORE_TURNS_ENV = {"FORCE_PROMPT_CACHING_5M": "1"}
CLI_TIMEOUT = 900  # seconds for one answer
_FLAGGED = "flagged for possible"  # "This content was flagged for possible cybersecurity risk": OpenAI's words, and codex's own where OpenAI gives none


class WasEnded(RuntimeError):
    """The program that asks the model, *by*, has no answer and passes on why: a check of the service, a limit that is used up, a connection that was lost. Which of them it is, only
    the words say. What can be tried anew it has tried anew by then, so nobody asks again.

    *ended* and *why* are what a review tells of it. A safety check says "try rephrasing your request", and that is seldom the user's own: they hear
    whose it is, and what they can do."""

    def __init__(self, by: str, said: object, *, refused: bool = False) -> None:
        words = "refusal" if refused else in_its_words(said)
        self.ended, self.why = "it was ended", f"{by} says why: {words}"
        self.by_a_check = refused or (by == "codex" and _FLAGGED in words)
        if refused:
            self.ended = "The safety check of the service answering for Claude ended the run"
            self.why = "A second run can go through."
        elif self.by_a_check:
            whose = "the safety check of the service in your Codex config" if _own_service() else "OpenAI's safety check"
            self.ended = f"{whose} ended the run"
            claude = f", or have Claude read the change: --backend {name}" if (name := _claude_here()) else ""
            self.why = (
                f"A second run can go through{claude}. "
                f'Codex passes on, and the request in it is code-intel\'s question (or your --prompt-file), not your change: "{words}"'
            )
        super().__init__(f"{by} has no answer and says why: {words}")


def is_a_stop(exc: object) -> TypeGuard[WasEnded]:
    """Whether a safety check ended the call."""
    return isinstance(exc, WasEnded) and exc.by_a_check


class UnreadAnswer(RuntimeError):
    """The model answered, and nobody knows what it found: the answer was cut off, or holds no list. Never a clean review."""


class NoRun(RuntimeError):
    """A run that gave nothing: how it ended, and what it took, as far as the service said that."""

    def __init__(self, why: str, use: Use) -> None:
        super().__init__(why)
        self.use = use


class NoBackend(RuntimeError):
    """No model can answer: the reason says how to get one, or to pass ``--no-model``."""


def ready(name: str) -> None:
    """:class:`NoBackend` when a review with ``--backend`` *name* could not ask its model. Nothing is asked here, so a review
    says it before it builds a graph."""
    if name == "codex":
        if shutil.which("codex") is None:
            raise NoBackend("the codex backend needs the codex CLI on PATH")
        if not _codex_login():  # without one codex sends its question all the same, and the change in it
            raise NoBackend(f"codex has no login that a review can use: {LOG_IN}")
        if why := login_out():
            raise NoBackend(why)
    elif name == "claude-agent":
        if shutil.which("claude") is None:
            raise NoBackend("the claude-agent backend needs the claude CLI on PATH")
    else:
        try:
            pick(name)
        except NoBackend as exc:
            if name != "auto" or not shutil.which("codex") or not (why := login_out()):
                raise
            raise NoBackend(f"{why}; for a review by Claude set ANTHROPIC_API_KEY or install the claude CLI") from exc


def first_choice(alone: bool) -> str:
    """The backend that ``--backend auto`` stands for on this machine: ``codex``, or ``auto`` for Claude as :func:`pick`
    finds it. A review that asks for nothing else (*alone*) goes to Codex where the user is logged in there; one that needs
    the graph or a second model goes to Claude, and to Codex where there is no Claude. No model is asked."""
    return "codex" if (alone or not _claude_here()) and _codex_can_review() else "auto"


def _claude_here() -> str:
    """The backend by which Claude can be asked on this machine, as :func:`pick` finds it; "" when by none."""
    try:
        return pick("auto")[0]
    except NoBackend:
        return ""


def codex_is_here() -> bool:
    """Whether codex is here, finds a login and gives up its shell; whether the service still takes that login is not asked. With
    :data:`EXEC_ENV` it is to run commands, which nobody gets who did not name codex."""
    if shutil.which("codex") is None or os.environ.get(EXEC_ENV):
        return False
    try:
        return _codex_login() and _keeps_its_shell() is False
    except (NoBackend, OSError):
        return False


def _codex_can_review() -> bool:
    return codex_is_here() and not login_out()


def _keeps_its_shell() -> bool | None:
    """Whether this codex cannot switch its shell off, as an old one: it is not asked then (:func:`_without_a_shell`). None when
    it does not say, such as on a busy machine: a later call may still go through."""
    try:
        with tempfile.TemporaryDirectory(prefix="code-intel-review-check-") as work, codex_env(shell=False) as env:
            return bool(_hands_left(env, work))
    except (NoBackend, OSError, subprocess.SubprocessError):
        return None


def who_reads(backend: str, model: str, checker: str, also: str = "", *, codex_first: bool = False, with_graph: str = "") -> str:
    """Which models get the change and at which company, in one line for the user, before anything is sent. *checker*: as in
    :func:`checking`; *also*: the model of ``--llm``, at the Anthropic API; *codex_first*: codex would have read it with a login that
    works, so where another one does, the line says why; *with_graph*: the model that reads the
    change with the code graph, by the same service, in place of *model*, which reads it where there is no graph."""
    who = [(model, _company(backend))]
    said = [f"{model} reads this change, at {who[0][1]}"]
    if with_graph:
        instead = f"; without the graph {model} reads it" if with_graph != model else ""
        said = [f"{with_graph} reads this change with the code graph, at {who[0][1]}{instead}"]
    other, same = _checkers(checker, "codex" if backend == "codex" else "claude") if checker != "none" else (None, None)
    if other is not None and other[0] == "codex" and _keeps_its_shell():  # one that does is not asked
        other = None
    for one, does in ((other, "checks what it says"), (same, "does where that fails" if other else "checks what it says")):
        if one is not None and (reader := (one[2], _company(one[0]))) not in who:
            who.append(reader)
            said.append(f"{one[2]} {does}, at {reader[1]}")
    said += [f"{also} reads it too, at {_company('api')}"] if also else []
    at_codex = [with_graph or model] if backend == "codex" else [other[2]] if other is not None and other[0] == "codex" else []
    to_codex = backend == "codex" or (other is not None and other[0] == "codex")
    claude = _claude_here() if backend in ("auto", "codex") else backend
    out = login_out() if backend != "codex" and (codex_first or checker != "none") and shutil.which("codex") else ""
    return (
        "; ".join(said)
        + "."
        + _at_what_speed(at_codex)
        + (f" With --backend {claude} --checker none only Claude gets it." if to_codex and claude else "")
        + (f" It does not go to Codex: {out}." if out else "")
    )


def _at_what_speed(models: list[str]) -> str:
    """A sentence for each of these *models*, which codex asks: at which speed it answers, where the user chose another than the standard one, and what that costs. codex knows
    which speeds a model has with this login."""
    if not models or not (speed := speed_chosen()):
        return ""
    listed, whose = _listed(), "" if os.environ.get(SPEED_ENV) else " that your Codex config names"

    def said(model: str) -> str:
        if listed and SPEEDS[speed] not in listed.get(model, ()):
            return f" {model} has no {speed} speed here, so it answers at the standard one."
        times = what_a_speed_costs(model, speed, today())
        price = f"for {times:g} times the standard price" if times else "and what that costs is not in code-intel's price list"
        return f" {model} answers at the {speed} speed{whose}, {price}; --speed standard takes the standard one."

    return "".join(map(said, models))


def gets_it(backend: str, model: str, does: str = "reads this change") -> str:
    """One model that gets the change outside a review by :func:`who_reads`, and at which company."""
    return f"{model} {does}, at {_company(backend)}.{_at_what_speed([model] if backend == 'codex' else [])}"


def _company(backend: str) -> str:
    """Whose service a backend's calls go to, as far as the user's own settings say it."""
    if backend != "codex":
        if backend != "api" and not (backend == "auto" and pick("auto")[0] == "api"):
            return "Anthropic, or the service that your claude command is set up for"
        elsewhere = _host(os.environ.get("ANTHROPIC_BASE_URL"))  # the SDK follows it
        return f"{elsewhere}, as ANTHROPIC_BASE_URL says" if elsewhere else "Anthropic, with your ANTHROPIC_API_KEY"
    try:
        service = _codex_service()
    except NoBackend:
        service = {}
    provider = str(service.get("model_provider", "openai"))
    own = [provider] if provider != "openai" else []
    own += [host] if (host := _host(service.get("openai_base_url"))) else []
    if own or "openai_base_url" in service:  # chatgpt_base_url is for the account's data alone: the model stays at OpenAI
        return f"the service in your Codex config{f' ({own[0]})' if own else ''}"
    elsewhere = _host(os.environ.get("OPENAI_BASE_URL"))  # codex has the variable; whether it follows it depends on its version
    return "OpenAI, through your codex" + (f" (or {elsewhere}, as OPENAI_BASE_URL says)" if elsewhere else "")


def _host(address: object) -> str:
    """The host of an address and nothing else of it: it can hold a password. "" when it names none."""
    text = str(address or "")
    try:
        return urlsplit(text if "//" in text else f"//{text}").hostname or ""
    except ValueError:
        return ""


def pick(name: str) -> tuple[str, Complete]:
    """``(backend name, complete)`` for ``auto``, ``api`` or ``claude``; ``claude-agent`` is :func:`pick_agent`."""
    api = bool(os.environ.get("ANTHROPIC_API_KEY")) and find_spec("anthropic") is not None
    cli = shutil.which("claude") is not None
    if name == "api" or (name == "auto" and api):
        if not api:
            package = "" if find_spec("anthropic") else f" and the anthropic package: {how_to_add(*EXTRA_PACKAGES['synthesis'])}"
            raise NoBackend(f"the api backend needs ANTHROPIC_API_KEY{package}")
        return "api", api_complete
    if name == "claude" or (name == "auto" and cli):
        if not cli:
            raise NoBackend("the claude backend needs the claude CLI on PATH")
        return "claude", claude_complete
    raise NoBackend(
        "no model backend: run `codex login` with the Codex CLI, set ANTHROPIC_API_KEY, or install the claude CLI; "
        "--no-model runs code-intel's checks alone"
    )


API_WRITES = 8000  # tokens of an answer, where the service does not say how many the model can write
#: The reasons with which the service ends an answer before the model does.
CUT_OFF = {
    "max_tokens": "the review reached its output token limit",
    "model_context_window_exceeded": "the question and the review together are longer than the model can hold",
}


def _check_claude_stop(reason: object, *, error: bool = False, result: object = None) -> None:
    """A refusal can come after a complete list. None of that text is a review."""
    if reason == "refusal":
        raise WasEnded("Claude", None, refused=True)
    if error:
        raise WasEnded("claude", result)
    if why := CUT_OFF.get(str(reason)):
        raise UnreadAnswer(why)


def _writes(said: object) -> int:
    """How many tokens the model can write, from what the service *said* of it (None: nothing)."""
    most = said.get("max_tokens") if isinstance(said, dict) else None
    return most if isinstance(most, int) and most > 0 else API_WRITES


def api_complete(prompt: str, model: str) -> str:
    return heard(lambda stopped: stopped.wait_for(lambda: _over_the_net(prompt, model)))


def _over_the_net(prompt: str, model: str) -> str:
    from code_intel.extras import require

    sdk = require("synthesis", "anthropic")
    with sdk.Anthropic() as client:
        try:  # by address: the oldest version of the library that we allow has no call for it, and later ones know other fields
            said = client.get(f"/v1/models/{quote(model, safe='')}", cast_to=object)
        except sdk.APIStatusError:  # a gateway that passes messages on and has no list of models
            said = None
        with client.messages.stream(model=model, max_tokens=_writes(said), messages=[{"role": "user", "content": prompt}]) as stream:
            msg = stream.get_final_message()
    # Partial JSON must never look like a clean review.
    _check_claude_stop(msg.stop_reason)
    return Reply("".join(getattr(b, "text", "") for b in msg.content), _claude_use(msg.usage.model_dump(), model))


def claude_complete(prompt: str, model: str) -> str:
    """One answer from the ``claude`` CLI, isolated as the module docstring says. Raises on any failure."""
    with tempfile.TemporaryDirectory(prefix="code-intel-review-model-") as work:
        return _claude(prompt, model, work, turns=1, tools="", timeout=CLI_TIMEOUT)


#: The agent may read the repository; these are its only tools. Nothing writes, runs or reaches the network.
AGENT_TOOLS = "Read,Grep,Glob"
AGENT_TURNS = 40  # reads before it must answer: enough to follow a walk two or three calls down in several files
AGENT_TIMEOUT = 1800  # seconds for one answer
AGENT_NOTE = (
    "\n\nYour working folder holds the repository at the change's head. Read it (Read, Grep, Glob) to do the walk: "
    "the callers, and the functions the changed code calls, two or three calls down, also in files the diff does not "
    "touch. Edit nothing. Then answer as asked above, with the JSON object alone."
)


def pick_agent(tree: Path) -> tuple[str, Complete]:
    """``(backend name, complete)`` for ``claude-agent``, reading *tree* (the change's head: :func:`export_tree`)."""
    if shutil.which("claude") is None:
        raise NoBackend("the claude-agent backend needs the claude CLI on PATH")
    return "claude-agent", agent_complete(tree)


def agent_complete(tree: Path) -> Complete:
    """``complete`` for ``--backend claude-agent``: the same prompt, plus :data:`AGENT_NOTE`, to the ``claude`` CLI
    working in *tree* (the change's head, exported) with read-only tools and up to :data:`AGENT_TURNS` turns. The
    review's prompt is the same as the one-call backends', so the two differ in what the model may read alone."""

    def complete(prompt: str, model: str) -> str:
        return _claude(prompt + AGENT_NOTE, model, str(tree), turns=AGENT_TURNS, tools=AGENT_TOOLS, timeout=AGENT_TIMEOUT)

    return complete


def head_of(repo: Path, sha: str, into: Path) -> folder_tools.Head:
    """What code-intel's own tools read of a change: the commit *sha* itself, or for changes that are not committed a tree of the
    open folder, with what git does not hold yet in *into*."""
    from code_intel.review.snapshot import WORKTREE, open_tree  # not at the top: that module loads the graph's code

    repo = repo.resolve()  # codex starts the tools in a folder of its own
    return folder_tools.Head(repo, open_tree(repo, into / "objects"), into / "objects") if sha == WORKTREE else folder_tools.Head(repo, sha)


def export_tree(repo: Path, sha: str, into: Path) -> Path:
    """The files of *repo* at *sha*, written under *into* (:func:`~code_intel.review.snapshot.extract`: no ``.git``, nothing of
    the checkout's own state, no link that leads out). With uncommitted changes as the head, the checkout's files
    (:func:`~code_intel.review.snapshot.lay_out`). Raises on any other failure."""
    from code_intel.review.snapshot import WORKTREE, extract, lay_out  # not at the top: it loads the graph's code

    if sha == WORKTREE:
        return lay_out(repo, into)
    extract(repo, sha, into, links=True)
    return into


def _claude(prompt: str, model: str, cwd: str, *, turns: int, tools: str, timeout: int) -> str:
    argv = [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        model,
        "--max-turns",
        str(turns),
        "--tools",
        tools,
        "--restricted",
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": {}}),
        "--no-session-persistence",
        "--permission-mode",
        "dontAsk",
    ]
    env = os.environ | ISOLATION_ENV | (ONE_TURN_ENV if turns == 1 else MORE_TURNS_ENV)
    proc = _run(argv, prompt, cwd, env, timeout)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude ended by itself, with exit {proc.returncode}: {_both_ends(proc.stderr or proc.stdout)}") from None
    _check_claude_stop(data.get("stop_reason"), error=bool(data.get("is_error")), result=data.get("result"))
    return Reply(str(data.get("result", "")), _claude_use(_table(data.get("usage")), model, data.get("total_cost_usd")))


def _tokens(usage: dict[str, object], key: str) -> int | None:
    """A count of *usage*; None when it is not there, which is not 0."""
    return count if isinstance(count := usage.get(key), int) else None


def _claude_use(usage: dict[str, object], model: str, dollars: float | None = None) -> Use:
    """:class:`Use` from a Claude ``usage``, where a prompt's tokens are counted apart: new, written to a cache, read. The
    last two may be left out when there are none."""
    new, output = _tokens(usage, "input_tokens"), _tokens(usage, "output_tokens")
    if new is None or output is None:
        return Use(model, dollars=dollars)
    written, cached = (_tokens(usage, key) or 0 for key in ("cache_creation_input_tokens", "cache_read_input_tokens"))
    return Use(model, new + written + cached, cached, written, output, dollars)


# -- stage 4: the other model family checks the candidates (code_intel.review.crosscheck) ------------------------------

CODEX_MODEL = "gpt-6.3-astra"
#: The model of a review with the code graph: a cheaper one, since the graph puts in front of it what decides.
GRAPH_MODEL = "gpt-6.2-sol"
#: How hard it thinks, said by name. Left to codex it is what the service's list of models says, and "low" where codex has no
#: such list: with an API key it never asks for one, and with a login it waits five seconds (seen on codex 0.179).
CODEX_EFFORT = "medium"
CLAUDE_MODEL = "claude-opus-5-5"  # the model of a Claude review, and of the Claude check of a Codex review
#: Said before a review by codex that has a shell (:data:`EXEC_ENV`): the change it reads may come from anyone.
CODEX_REACH = "codex runs commands on this machine and can see your tokens: use it only on changes you trust"


def checker(name: str) -> tuple[str, Complete, str] | None:
    """``(backend, complete, model)`` of the other family for stage 4, or None when there is none (``auto`` without
    the codex CLI, or ``none``). The review says so in that case; it never claims a check that did not run. ``claude`` is
    the same family, so it is refused."""
    if name == "none":
        return None
    if name == "claude":
        raise NoBackend(
            "a review by Claude is checked by the other family (--checker codex or auto); --checker claude is for --verify, to check "
            "another family's findings, and for a review by Codex"
        )
    if shutil.which("codex") is None:
        if name == "codex":
            raise NoBackend("the codex checker needs the codex CLI on PATH; --checker none skips stage 4")
        return None
    if why := login_out():
        if name == "codex":
            raise NoBackend(why)
        return None
    return "codex", codex_complete, CODEX_MODEL


def claude_checker(name: str) -> tuple[str, Complete, str] | None:
    """:func:`checker` for a review Codex wrote (``--backend codex``): the other family is Claude, by the API or the
    CLI as :func:`pick` finds it. ``codex`` is the same family, so it is refused."""
    if name == "none":
        return None
    if name == "codex":
        raise NoBackend("a review by Codex is checked by the other family: --checker claude or auto")
    try:
        backend, complete = pick("auto")
    except NoBackend:
        if name == "claude":
            raise NoBackend("the claude checker needs ANTHROPIC_API_KEY or the claude CLI; --checker none skips stage 4") from None
        return None
    return backend, complete, CLAUDE_MODEL


def same_family(reviewer: str) -> tuple[str, Complete, str] | None:
    """The reviewer's own family, to check its issues when the other family is missing or fails: Claude (the API or
    the CLI, as :func:`pick` finds it) for a Claude review, Codex for a Codex one. None when it is missing too."""
    if reviewer == "codex":
        return ("codex", codex_complete, CODEX_MODEL) if shutil.which("codex") else None
    try:
        name, complete = pick("auto")
    except NoBackend:
        return None
    return name, complete, CLAUDE_MODEL


def _checkers(name: str, reviewer: str) -> tuple[tuple[str, Complete, str] | None, tuple[str, Complete, str] | None]:
    """Who checks a review by *reviewer* (``claude`` or ``codex``): the other family, and the reviewer's own, which answers
    where the other is missing or fails."""
    return (claude_checker if reviewer == "codex" else checker)(name), same_family(reviewer)


class Checking:
    """Stage 4's model calls, never silently skipped. The other family answers while it can; when it is missing, or
    a call to it fails (a usage limit, a network error), the reviewer's own family answers that call and every later
    one, so a run never ends with its findings unchecked because one family was out. A same-family check is weaker
    than a cross-family one, so the run says which family answered how many calls, and why (:meth:`stats`)."""

    def __init__(self, other: tuple[str, Complete, str] | None, same: tuple[str, Complete, str] | None, why: str = ""):
        self.other, self.same = other, same
        self.why = why  # why the same family answers ("" while the other one does)
        self.calls = {"other": 0, "same": 0}
        self.errors: list[str] = []
        self._heard: set[str] = set()  # why, each once: units are checked side by side, and all fail alike
        self._lock = threading.Lock()

    @property
    def model(self) -> str:
        """Who checked, as the review's ``checked_by`` says it: the other family's model, the same family's marked so,
        or both."""
        other = self.other[2] if self.other is not None and (self.calls["other"] or not self.calls["same"]) else ""
        same = f"{self.same[2]} (same family: {self.why})" if self.same is not None and (self.calls["same"] or not other) else ""
        return " + ".join(x for x in (other, same) if x)

    def complete(self, prompt: str, _model: str) -> str:
        other = self.other
        if other is not None and not self.why:
            try:
                out = other[1](prompt, other[2])
            except Exception as exc:  # the same family answers instead, and the run says why
                with self._lock:
                    said = in_a_report(exc) if str(exc) in self._heard else apart(exc)
                    self._heard.add(str(exc))
                    self.errors.append(said if is_a_stop(exc) else f"{type(exc).__name__}: {said}")
                    reason = exc.ended if is_a_stop(exc) else str(exc) if isinstance(exc, NoBackend) else type(exc).__name__
                    self.why = self.why or f"the {other[0]} check failed: {reason}"
                if self.same is None:
                    raise
            else:
                with self._lock:
                    self.calls["other"] += 1
                return out
        if self.same is None:
            raise NoBackend("no model family is available to check the findings")
        out = self.same[1](prompt, self.same[2])
        with self._lock:
            self.calls["same"] += 1
        return out

    def stats(self) -> dict[str, object]:
        return {
            "other": self.other[2] if self.other is not None else "",
            "same": self.same[2] if self.same is not None else "",
            "calls": dict(self.calls),
            "why_same": self.why,
            "errors": self.errors[:5],
        }


def checking(name: str, reviewer: str, calls: list[Use]) -> Checking | None:
    """Stage 4 for a review by *reviewer* (``claude`` or ``codex``) with ``--checker`` *name*: None for ``none`` or
    when no family is available at all; else a :class:`Checking`, the other family first. A missing other family
    stops the review only when it was named (``--checker codex`` for a Claude review); with ``auto`` the same family
    checks, and says so. *calls*: what each call takes is added to it (:func:`counted`)."""
    if name == "none":
        return None
    other, same = (one and (one[0], counted(one[1], calls), one[2]) for one in _checkers(name, reviewer))
    if other is None:
        out = login_out() if shutil.which("codex") else "the codex CLI is not on PATH"
        why = out if reviewer != "codex" else "neither ANTHROPIC_API_KEY nor the claude CLI"
        return Checking(None, same, why) if same is not None else None
    return Checking(other, same)


def codex_complete(prompt: str, model: str) -> str:
    """One answer from ``codex exec``. The prompt holds all it needs. Raises on any failure."""
    return _without_a_shell(prompt, model, timeout=CLI_TIMEOUT)


def _without_a_shell(
    prompt: str,
    model: str,
    *,
    timeout: int | Callable[[], float],
    head: folder_tools.Head | None = None,
    mcp: list[str] | None = None,
    events: Path | None = None,
    record: Path | None = None,
) -> str:
    """One answer from ``codex exec`` in an empty folder, by a model that runs no command and opens no file. *head*: what it
    reads through :mod:`code_intel.review.folder_tools`. *record*: a folder that gets codex's own record of the run, also of one that was ended; without it
    codex keeps none."""
    speed = _speed()
    with tempfile.TemporaryDirectory(prefix="code-intel-review-check-") as work, codex_env(shell=False, head=head, speed=speed) as env:
        if left := _hands_left(env, work, timeout) if callable(timeout) else _hands_left(env, work):
            raise NoBackend(
                f"this codex cannot switch off its {' and '.join(left)}, so it could read your files and was not asked: "
                "update codex to 0.147 or newer"
            )
        try:
            return _codex_exec(
                model,
                prompt,
                cwd=work,
                out=work,
                env=env,
                timeout=timeout,
                mcp=mcp,
                events=events,
                recorded=record is not None,
                speed=speed,
            )
        finally:
            if record is not None and (kept := Path(env["CODEX_HOME"], "sessions")).is_dir():  # its home folder goes with this block
                shutil.copytree(kept, record, dirs_exist_ok=True)


ENDS_WITHIN = 2  # seconds that codex gets to end by itself


def _run_while(
    argv: list[str], prompt: str, cwd: str | Path, env: dict[str, str], left: Callable[[], float], events: Path
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for a program that gets more time while it works: *left* says how many seconds it has from now on. What it says goes
    into *events* as it comes: so it is there however the program ends. *prompt* is a file to it, whole before it starts: into a pipe goes only what fits,
    and ``communicate`` of a Python before 3.13.10 sends nothing more after its first timeout, so a program that began to read late waited for the rest for ever."""
    children = current.get() or Children()
    with events.open("w") as said, tempfile.TemporaryFile() as given, tempfile.TemporaryFile(mode="w+") as errors:
        given.write(prompt.encode())
        given.seek(0)
        with children.model(lambda: subprocess.Popen(argv, stdin=given, stdout=said, stderr=errors, cwd=cwd, env=env)) as proc:
            try:
                if not children.wait_for_model(proc, left):
                    children.check()  # a call that was stopped is none that failed: nobody asks it again, or somebody else
                    raise subprocess.TimeoutExpired(argv[:2], 0)
            except BaseException:
                with stop_waits():
                    proc.terminate()
                    try:
                        proc.wait(ENDS_WITHIN)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                raise
            errors.seek(0)
            return subprocess.CompletedProcess(argv, proc.returncode, events.read_text(errors="replace"), errors.read())


def _run(argv: list[str], prompt: str, cwd: str | Path, env: dict[str, str], seconds: int) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for a model's program: it ends with the review, whichever thread asks (:func:`code_intel.review.latency.heard`)."""
    until = time.monotonic() + seconds
    with scratch_folder() as folder:
        try:
            return heard(lambda _stopped: _run_while(argv, prompt, cwd, env, lambda: until - time.monotonic(), folder / "said"))
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(exc.cmd, seconds) from None


def _codex_exec(
    model: str,
    prompt: str,
    *,
    cwd: str | Path,
    out: str,
    env: dict[str, str],
    timeout: int | Callable[[], float],
    mcp: list[str] | None = None,
    events: Path | None = None,
    execute: bool = False,
    recorded: bool = False,
    speed: str = "",
) -> str:
    """Run :func:`codex_review_argv` and return the answer, which codex writes under *out*. *recorded*: codex writes its own record in its home folder. *events*: the file that keeps
    its event stream, also of a run that was ended. *timeout*: seconds, or what says how many are left while it runs. *speed*: the one that *env* asks for."""
    answer = os.path.join(out, "answer.txt")
    argv = [arg for arg in codex_review_argv(model, answer, mcp, execute=execute) if arg != "--ephemeral" or not recorded]

    if events is not None:
        events.parent.mkdir(parents=True, exist_ok=True)
    if callable(timeout):
        proc = _run_while(argv, prompt, cwd, env, timeout, events or Path(out, "events.jsonl"))
    else:
        proc = _run(argv, prompt, cwd, env, timeout)
        if events is not None:
            events.write_text(proc.stdout or "")
    # The last message or the answer file can precede a failed turn.
    stream = _events(proc.stdout)
    for event in reversed(stream):
        if event.get("type") == "turn.completed":
            break
        if event.get("type") in _ENDS:
            ended = WasEnded("codex", _end_message(event))
            if ended.by_a_check or event.get("type") == "turn.failed":
                raise ended if ended.by_a_check else _no_answer(proc)
    text = open(answer).read() if os.path.exists(answer) else ""
    if not text and proc.returncode == 0:
        # a sandbox that hides the answer file's folder: the final message is on stdout (the last one)
        text = last_agent_message(proc.stdout)
    if not text:
        raise _no_answer(proc)
    return Reply(text, _codex_use(stream, model, speed))


# -- the codex reviewer (``--backend codex``) -------------------------------------------------------------------------

#: What every codex call runs without: tools that reach past its folder or the machine (apps and plugins, the browser,
#: computer use, image generation), hooks, memories, and the login shell that codex starts to note its settings, which runs
#: the user's own start-up files.
CODEX_REVIEW_OFF = (
    "memories",
    "hooks",
    "shell_snapshot",
    "apps",
    "plugins",
    "remote_plugin",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "computer_use",
    "image_generation",
)
#: What a codex call does not get when its prompt holds all it needs: a shell, and a way to open a picture. The names are
#: codex's own; it can switch both off since 0.147.
CODEX_HANDS = ("shell_tool", "view_image")
#: The settings of every codex call: no project docs, nothing from the folders above its own, no analytics, no web search,
#: no list of skills, none of the skills that codex brings along, and no agents that the model starts by itself: what those
#: read and write is in no count that codex gives, so neither the price of a review nor its limit would know of it.
CODEX_REVIEW_CONFIG: dict[str, object] = {
    "project_doc_max_bytes": 0,
    "project_root_markers": [],
    "analytics": {"enabled": False},
    "web_search": "disabled",
    "skills": {"include_instructions": False, "bundled": {"enabled": False}},
    "agents": {"enabled": False},
}
#: How many tokens of one answer of a tool codex hands to the model. Of more than 10,000 it cuts the middle out by itself: of 1,600 lines that code-intel gave, 585
#: arrived. Where all the tools are ours, they say how much comes. A script of the model that asks for several has the same limit once more, and only the model can
#: raise that one: the question says how (:mod:`code_intel.review.one_reader`).
MOST_OF_AN_ANSWER = 100_000
#: What codex keeps a login in, the locks that keep two calls from writing it at once, and the file of variables it reads
#: at its start, where the key of the user's own service can stand.
CODEX_LOGIN = ("auth.json", "auth.json.lock", "auth.lock", ".env")
#: codex's own variables that a call keeps: a login, and how its service is reached. The others name folders, servers and
#: logs of the user's codex.
CODEX_VARIABLES = (
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "CODEX_AUTHAPI_BASE_URL",
    "CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL",
    "CODEX_AGENT_IDENTITY_JWKS_BASE_URL",
    "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
    "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
    "CODEX_CA_CERTIFICATE",
    "CODEX_OSS_BASE_URL",
    "CODEX_OSS_PORT",
)
#: What codex itself reads in the home folder to log in to a cloud.
CODEX_CLOUD_LOGIN = (".aws", ".config/gcloud")
#: The settings of the user's that say where the model is reached (a company's own service, a proxy, a local model) and
#: with which login.
CODEX_SERVICE = (
    "model_provider",
    "model_providers",
    "openai_base_url",
    "chatgpt_base_url",
    "forced_login_method",
    "forced_chatgpt_workspace_id",
)
#: The speeds that a user can choose in codex besides the standard one (``/fast``, ``/ultrafast``): the name in codex's config, and the one that codex's list of
#: models and its requests have for it (https://learn.chatgpt.com/docs/agent-configuration/speed). "flex" is none: it is slower, and codex sends it also
#: to a model that has none.
SPEEDS = {"fast": "priority", "ultrafast": "ultrafast"}
STANDARD = "standard"
#: When set, one of these names, or ``standard``: the speed of each codex call, whatever the user's config names (:func:`at_speed`, ``--speed``). The program that asks
#: with the code graph has it with its environment.
SPEED_ENV = "CODE_INTEL_CODEX_SPEED"
#: When set, a folder: each ``codex exec`` call of the codex reviewer also writes its JSON event stream there (``--json``),
#: one file per call, ``<draw>-<attempt>.jsonl`` (attempt 2 is a re-prompt), so a run can be read call by call. Off by
#: default; the files stay where the caller points.
EVENTS_ENV = "CODE_INTEL_CODEX_EVENTS"


#: When set, the bin folder of an environment the change's head is installed in, with its test dependencies: the codex
#: reviewer may RUN code there (python, pytest) to check a contract the change relies on. The sandbox becomes
#: workspace-write with no network (writes land in the disposable export of the head, and the temp folder), the folder
#: goes first on PATH, and the note names its interpreter by absolute path: codex runs commands in a login shell whose
#: profile may put another python first (the shell also gets an empty ``ZDOTDIR``, so zsh reads no user profile). A
#: folder without an executable ``python`` fails before any model call. The caller builds the environment beforehand,
#: and its ``python`` and ``pytest`` should be wrappers that cap each run's time: a hung run otherwise holds the draw
#: until :data:`AGENT_TIMEOUT`.
EXEC_ENV = "CODE_INTEL_CODEX_EXEC"
CODEX_EXEC_NOTE = (
    "\n\nYour working folder holds the repository at the change's head, installed with its test dependencies. Read it "
    "with read-only commands (rg, cat, sed -n) to do the walk: the callers, and the functions the changed code calls, "
    "two or three calls down, also in files the diff does not touch. You can also RUN code to check a contract or an "
    "invariant the change relies on: run python as {bin}/python and pytest as {bin}/pytest (a bare `python` may be "
    "another interpreter). Keep each run short: one test file, or a few lines. What you write goes to a scratch copy, "
    "and there is no network. Then answer as asked above, with the JSON object alone."
)
#: The same, for a prompt of the user's own (which gets no walk note): where the interpreter is, and the rules.
CODEX_EXEC_PATHS = (
    "\n\nYou can RUN code here: python as {bin}/python and pytest as {bin}/pytest (a bare `python` may be another "
    "interpreter). What you write goes to a scratch copy, and there is no network."
)


def codex_review_argv(model: str, answer: str, mcp: list[str] | None = None, *, execute: bool = False) -> list[str]:
    """The ``codex exec`` command of the codex reviewer and of the codex checker: read-only sandbox (no writes, no
    network), no session saved, no exec-policy rules files; its settings are those of :func:`codex_env`. The answer goes to
    *answer*; the prompt to stdin. *mcp*: ``-c`` values for the one MCP server ``--graph-tools`` gives it
    (:mod:`code_intel.review.graph_tools`). ``--json``: the event stream on stdout, which says what the call took.
    *execute*: a workspace-write sandbox with no network (:data:`EXEC_ENV`), so the model can run
    code."""
    sandbox = (
        ["--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=false"] if execute else ["--sandbox", "read-only"]
    )
    argv = ["codex", "exec", "-m", model, *sandbox, "--skip-git-repo-check", "--ephemeral", "--ignore-rules"]
    if model == CODEX_MODEL:  # a different model keeps the effort that codex has for it
        argv += ["-c", f'model_reasoning_effort="{CODEX_EFFORT}"']
    for override in mcp or ():
        argv += ["-c", override]
    return [*argv, "--json", "-o", answer, "-"]


@contextmanager
def at_speed(speed: str) -> Iterator[None]:
    """Until its end each codex call is made at this *speed*: one of :data:`SPEEDS`, or :data:`STANDARD`."""
    was = os.environ.get(SPEED_ENV)
    os.environ[SPEED_ENV] = speed
    try:
        yield
    finally:
        if was is None:
            del os.environ[SPEED_ENV]
        else:
            os.environ[SPEED_ENV] = was


def _speed() -> str:
    """The speed at which codex is asked, one of :data:`SPEEDS`; "" for the standard one. :data:`SPEED_ENV` says it, else the user's Codex config, as for all else that they
    ask codex. One that they switched off there (``features.fast_mode``) they do not have."""
    if said := os.environ.get(SPEED_ENV):
        if said not in (STANDARD, *SPEEDS):
            raise NoBackend(f"{SPEED_ENV}={said}: there are {', '.join((STANDARD, *SPEEDS))}")
        return "" if said == STANDARD else said
    config = _codex_config()
    chosen = next((name for name, tier in SPEEDS.items() if config.get("service_tier") in (name, tier)), "")
    return chosen if _table(config.get("features")).get(f"{chosen}_mode", True) else ""


def speed_chosen() -> str:
    """:func:`_speed`, for a line to the user: "" also where the config cannot be read, which the call itself says."""
    try:
        return _speed()
    except NoBackend:
        return ""


@contextmanager
def codex_env(*, shell: bool = True, head: folder_tools.Head | None = None, speed: str = "") -> Iterator[dict[str, str]]:
    """The environment of one codex call: a new home folder, with a ``.codex`` that is its ``CODEX_HOME``. They hold what a
    login needs and nothing else: links to :data:`CODEX_LOGIN` and :data:`CODEX_CLOUD_LOGIN`, and a config file with the
    settings of the call and :data:`CODEX_SERVICE` of the user's. Of codex's own variables it keeps
    :data:`CODEX_VARIABLES` and those that the user's provider names. So what codex looks for in a home folder is not there: it
    puts the ``AGENTS.md`` of its folder into every prompt, and a skill when its name stands in the prompt behind a dollar
    sign, and no setting turns either off as a whole. A renewed login lands in the user's own file: codex follows the link.

    In a config file codex passes over a feature that it does not know, on the command line it refuses to start. Without
    *shell* the model runs no command and opens no picture. *head*: what it reads with code-intel's own tools. *speed*: at which it answers, "" for the standard one."""
    off = (*CODEX_REVIEW_OFF, *(() if shell else CODEX_HANDS))
    service = _codex_service()
    features = dict.fromkeys(off, False) | ({f"{speed}_mode": True} if speed else {})
    config = CODEX_REVIEW_CONFIG | {"features": features} | ({"service_tier": speed} if speed else {}) | service
    if not shell:
        config["tool_output_token_limit"] = MOST_OF_AN_ANSWER
    if head is not None:
        config["mcp_servers"] = {folder_tools.SERVER: folder_tools.server(head)}
    provider = _chosen_provider(service)  # it can name variables that hold a key or a header
    keep = {*CODEX_VARIABLES, provider.get("env_key"), *_table(provider.get("env_http_headers")).values()}
    scratch = ScratchDir.create()  # its removal never follows a link; a TemporaryDirectory can, in older Pythons
    try:
        home = scratch.path
        codex = home / ".codex"
        codex.mkdir()
        for name in CODEX_LOGIN:
            (codex / name).symlink_to(_codex_home().resolve() / name)
        for name in CODEX_CLOUD_LOGIN:
            if (mine := Path.home().resolve() / name).exists():
                (home / name).parent.mkdir(exist_ok=True)
                (home / name).symlink_to(mine)
        (codex / "config.toml").write_text("".join(f"{key} = {_toml(value)}\n" for key, value in config.items()))
        if not shell:  # nowhere to act: else codex's patch tool still says whether a file is there and has a certain line
            (codex / "environments.toml").write_text('default = "none"\n')
        kept = {name: value for name, value in os.environ.items() if not name.startswith("CODEX_") or name in keep}
        yield kept | {"HOME": str(home), "CODEX_HOME": str(codex)}
    finally:
        scratch.remove()


def _hands_left(env: dict[str, str], cwd: str, left: Callable[[], float] | None = None) -> list[str]:
    """Which of :data:`CODEX_HANDS` a call in *env* would still have, by what codex itself says. A codex that does not
    know a name passes over its setting without a word, and the model keeps the tool. Raises when codex cannot say it. *left*: how many seconds whoever asks
    still waits; it is asked again and again, so a review that is ended does not wait for this."""
    argv = ["codex", "features", "list"]  # a line each: the name, its stage, whether it is on
    if left is None:
        said = _run(argv, "", cwd, env, 60)
    else:
        until = time.monotonic() + 60
        said = _run_while(argv, "", cwd, env, lambda: min(until - time.monotonic(), left()), Path(cwd, "features.txt"))
    if said.returncode:  # such as a provider of the user's that this codex does not take
        raise NoBackend("codex could not say which tools it has, so it was not asked: run `codex features list` to see why")
    rows = [line.split() for line in said.stdout.splitlines()]
    off = {row[0] for row in rows if len(row) > 2 and row[-1] == "false" and "removed" not in row}
    return [hand for hand in CODEX_HANDS if hand not in off]


def graph_model() -> str:
    """The model of a review with the code graph where the user names none: the cheaper one if codex lists it for this account, else the one that a review
    without the graph has. Of a service of the user's own codex has no list."""
    return GRAPH_MODEL if not _own_service() and GRAPH_MODEL in _listed() else CODEX_MODEL


def _listed() -> dict[str, set[str]]:
    """The models that codex lists for this account, each with the speeds that it has besides the standard one, as requests name them; empty where codex does not say it."""
    try:  # it asks no model, and takes a tenth of a second; a codex that does not know the question knows no such model
        said = subprocess.run(
            ["codex", "debug", "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=True
        )
        return {str(row.get("slug")): _speeds_of(row) for row in json.loads(said.stdout)["models"]}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _speeds_of(row: dict[str, object]) -> set[str]:
    """The speeds in one *row* of that list. What is in no form that codex has for them is passed over: the choice of the model does not hang on it."""
    tiers = row.get("service_tiers")
    names = [_table(tier).get("id", tier) for tier in tiers] if isinstance(tiers, list) else []
    return {name for name in names if isinstance(name, str)}


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _codex_config() -> dict[str, object]:
    """The user's own Codex config, with what the profile that it names has in place of it."""
    path = _codex_home() / "config.toml"
    try:
        config = tomllib.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError) as exc:  # it may name another service, so nothing is sent
        reason = exc.strerror if isinstance(exc, OSError) else exc  # the whole text of an OSError names the user's folder
        raise NoBackend(f"your Codex config cannot be read: {reason}") from exc
    profile = _table(_table(config.get("profiles")).get(str(config.get("profile"))))
    return config | profile | {"features": _table(config.get("features")) | _table(profile.get("features"))}


def _codex_service() -> dict[str, object]:
    """Where the user's own Codex config sends its calls. Without this the code would go to the default service, although
    the user chose another one."""
    config = _codex_config()
    if "authorization_url" in _table(
        _chosen_provider(config).get("gateway_oauth")
    ):  # that login is codex's own, in the keychain or its folder
        raise NoBackend("a review cannot use the login that codex keeps for a company's gateway (gateway_oauth)")
    return {key: _with_the_users_home(config[key]) for key in CODEX_SERVICE if key in config}


def _table(value: object) -> dict[str, object]:
    """*value*, or an empty table for one of another shape (such a setting codex refuses itself, and says why)."""
    return value if isinstance(value, dict) else {}


def _chosen_provider(config: dict[str, object]) -> dict[str, object]:
    return _table(_table(config.get("model_providers")).get(str(config.get("model_provider"))))


def _with_the_users_home(settings: object, name: str = "") -> object:
    """*settings* of the user's config, in which a program that prints a token starts with the user's own home folder, as
    before: codex itself has another one."""
    if not isinstance(settings, dict):
        return settings
    mine = {key: _with_the_users_home(value, key) for key, value in settings.items()}
    args, start = mine.get("args", []), mine.get("cwd", "")
    if name in ("auth", "credential_export") and "command" in mine and isinstance(args, list) and isinstance(start, str):
        codex = _codex_home().resolve()
        own = [f"HOME={Path.home()}", f"CODEX_HOME={codex}"]
        mine |= {"command": "/usr/bin/env", "args": [*own, mine["command"], *args]}
        if name == "auth":  # in the folder the user names, else in that of the config: never in the one codex runs in
            mine["cwd"] = str(codex / os.path.expanduser(start))
    return mine


def _toml(value: object) -> str:
    """*value* as TOML writes it on one line; strings, numbers and booleans look as in JSON."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(key)} = {_toml(one)}" for key, one in value.items()) + "}"
    return "[" + ", ".join(map(_toml, value)) + "]" if isinstance(value, list) else json.dumps(value, ensure_ascii=False, default=str)


#: What a user without a login can do. One that codex keeps in the system's keychain belongs to the user's own CODEX_HOME
#: and is not found from the one of a call (:func:`codex_env`).
LOG_IN = (
    'run `codex login`, with `cli_auth_credentials_store = "file"` in your Codex config if it uses the system\'s keychain, or '
    "set CODEX_API_KEY"
)


def _codex_login() -> bool:
    """Whether a codex call finds a login to send: in the user's auth.json or in one of the two variables that ``codex exec``
    reads. Whether it still holds only the service can say (:func:`login_out`). A service of the user's own may need none, or another one. Any
    other key (OPENAI_API_KEY, the ``.env`` file) is not sent."""
    return _own_service() or _holds_something(_codex_home() / "auth.json") or any(os.environ.get(k) for k in _LOGIN_VARIABLES)


_LOGIN_VARIABLES = ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")


def _own_service() -> bool:
    """The user's Codex config sends its calls to another service than OpenAI's."""
    service = _codex_service()
    return service.get("model_provider", "openai") != "openai" or "openai_base_url" in service


def login_out() -> str:
    """Why codex cannot use the ChatGPT login it has, as the service says it; "" when it can, or nobody can say. Of an API key, a
    token in a variable or a service of the user's own codex cannot say it either: the call itself shows that."""
    file = _codex_home() / "auth.json"
    try:
        if _own_service() or any(os.environ.get(k) for k in _LOGIN_VARIABLES):
            return ""
        if not _table(_table(json.loads(file.read_text(encoding="utf-8"))).get("tokens")).get("access_token"):
            return ""
        refused = _refused(file, file.stat().st_mtime_ns)
    except (NoBackend, OSError, ValueError):
        return ""
    return "codex cannot use its login right now, and `codex login` makes a new one" if refused else ""


@functools.lru_cache(maxsize=1)
def _refused(_file: Path, _changed: int) -> bool:
    """The answer for one state of the login file: it is asked once, and again when a new login or a renewed one is written."""
    try:
        with tempfile.TemporaryDirectory(prefix="code-intel-review-check-") as work, codex_env(shell=False) as env:
            return _account_is_gone(env, work)
    except (NoBackend, OSError, subprocess.SubprocessError, ValueError):
        return False


ACCOUNT_TIMEOUT = 15  # seconds for what codex says of its account; then the review goes on without it


def _account_is_gone(env: dict[str, str], cwd: str) -> bool:
    """codex has a login and no account to it: the service takes neither the login nor a renewal. It is asked of codex's own server, as
    its editor plug-ins do, about the account alone: no model is asked, and nothing of the change is in it. The service names the
    account only to a login that holds. Only where it does not, codex is asked once more, with a renewal of the login."""
    argv = ["codex", "app-server"]
    server = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )

    def end() -> None:  # with all that it started: the codex of npm is a program that runs another one
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(server.pid, signal.SIGKILL)

    late = threading.Timer(ACCOUNT_TIMEOUT, end)
    late.start()

    def ask(n: int, method: str, params: dict[str, object]) -> dict[str, object]:
        assert server.stdin is not None and server.stdout is not None
        with suppress(BrokenPipeError):  # it has ended, and says nothing
            print(json.dumps({"id": n, "method": method, "params": params}), file=server.stdin, flush=True)
        said = (_table(json.loads(line)) for line in server.stdout)
        return _table(next((one for one in said if one.get("id") == n), {}).get("result"))

    try:
        ask(1, "initialize", {"clientInfo": {"name": "code-intel", "title": None, "version": "0"}})
        with suppress(BrokenPipeError):
            print(json.dumps({"method": "initialized"}), file=server.stdin, flush=True)
        if ask(2, "account/read", {"refreshToken": False}).get("account"):
            return False
        told = ask(3, "account/read", {"refreshToken": True})
        return "account" in told and told["account"] is None and told.get("requiresOpenaiAuth") is True
    finally:
        late.cancel()
        end()
        with suppress(OSError):  # what was still to be written has no reader
            server.communicate()


def _holds_something(file: Path) -> bool:
    """Whether *file* is there and is not blank: no text, or JSON in which nothing has a value."""
    try:
        text = file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    try:
        kept = json.loads(text)
    except ValueError:
        return bool(text)
    return any(kept.values()) if isinstance(kept, dict) else bool(kept)


#: The events of ``codex exec --json`` that say that the turn is over without an answer. A warning is an ``item.completed`` with an item of the type "error".
_ENDS = ("error", "turn.failed")
_MOST_WORDS = 600  # characters of what is said of an end


def in_its_words(said: object) -> str:
    """What was *said* of an end, on one line and from its beginning, where the reason stands; of a message in JSON its field ``message``."""
    text = str(said or "")
    with suppress(ValueError):
        whole = _table(json.loads(text))
        text = str(_table(whole.get("error")).get("message") or whole.get("message") or text)
    text = " ".join(text.split())
    return text if len(text) <= _MOST_WORDS else f"{text[:_MOST_WORDS]} …"


def why_it_ended(exc: Exception) -> str:
    """The reason on one line; its kind stands before it where that is no sentence of this module."""
    text = " ".join(str(exc).split())
    return text if type(exc) in (WasEnded, UnreadAnswer, NoRun, NoBackend, RuntimeError) else f"{type(exc).__name__}: {text}"


def why_there_is_none(exc: Exception) -> str:
    """:func:`why_it_ended` for a review: of an end by a safety check who ended the run and what the user can do, too."""
    return f"{exc.ended}. {exc.why}" if is_a_stop(exc) else why_it_ended(exc)


def in_a_report(exc: Exception) -> str:
    """What a report says of a call without an answer. A service's error can hold a piece of a key or an inner address, and a report is posted: it has our own
    words alone, and those of an end by a safety check, which can stand in both. What else was said is for the error output (:func:`apart`)."""
    if is_a_stop(exc) or isinstance(exc, NoBackend):
        return why_there_is_none(exc)
    return (
        "its answer could not be read, and the error output has more"
        if isinstance(exc, UnreadAnswer)
        else "the error output has the reason"
    )


#: Before the words of a call without an answer, on the error output; :mod:`code_intel.review.around` hands on such a line of the program that it runs.
NO_ANSWER = "Note: a model gave no answer: "


def on_the_error_output(line: str) -> None:
    """Without one, Python would print *line* to the standard output, into the report."""
    if sys.stderr is not None:
        print(line, file=sys.stderr, flush=True)


def apart(*failed: Exception) -> str:
    """Write why each of these calls *failed* to the error output, and give what a report says in place of it (:func:`in_a_report`)."""
    for why in dict.fromkeys(why_it_ended(exc) for exc in failed if in_a_report(exc) != why_there_is_none(exc)):
        on_the_error_output(f"{NO_ANSWER}{why}")
    return "; ".join(dict.fromkeys(map(in_a_report, failed)))


def _both_ends(text: str) -> str:
    """Of what a program wrote before it ended by itself: nobody knows where in it the reason stands."""
    text = " ".join(text.split())
    return text if len(text) <= _MOST_WORDS else f"{text[: _MOST_WORDS // 2]} … {text[-_MOST_WORDS // 2 :]}"


def _end_message(event: dict[str, object]) -> object:
    return event.get("message") or _table(event.get("error")).get("message")


def _no_answer(proc: subprocess.CompletedProcess[str]) -> RuntimeError:
    """Why ``codex exec`` gave no answer: its own error, or, where a review finds no login, what the user can do."""
    if _codex_login():
        ends = [_end_message(e) for e in _events(proc.stdout) if e.get("type") in _ENDS]
        if said := [one for one in ends if in_its_words(one)]:
            return WasEnded("codex", said[-1])
        text = proc.stderr or proc.stdout
        # A PATH warning before the failed servers and a long transport trace after them can hide their names.
        if len(text) > _MOST_WORDS:
            _, failure, details = text.rpartition("required MCP servers failed to initialize:")
            text = failure + details
        return RuntimeError(f"codex ended by itself, with exit {proc.returncode}: {_both_ends(text)}")
    return NoBackend(f"codex gave no answer, and there is no login in its auth.json: {LOG_IN}")


def pick_codex(
    repo: Path, sha: str, into: Path, *, note: bool = True, graph_tools: GraphTools | None = None, head: folder_tools.Head | None = None
) -> tuple[str, Complete]:
    """``(backend name, complete)`` for ``codex``, reading *repo* at *sha* (:func:`head_of`). *into*: a folder for what that needs.
    *head*: what :func:`head_of` gave, when the caller reads it, too."""
    if shutil.which("codex") is None:
        raise NoBackend("the codex backend needs the codex CLI on PATH")
    folder = export_tree(repo, sha, into) if exec_bin() else None  # code runs in files
    return "codex", codex_review_complete(folder or head or head_of(repo, sha, into), note=note, graph_tools=graph_tools)


def codex_review_complete(files: folder_tools.Head | Path, *, note: bool = True, graph_tools: GraphTools | None = None) -> Complete:
    """``complete`` for ``--backend codex``: the review's prompt, plus :data:`folder_tools.NOTE` (*note*; a prompt of the
    user's own goes as it is), to a ``codex exec`` that has no shell. It reads *files* with code-intel's own tools.

    With *graph_tools* (``--graph-tools``), each call is a draw that also has code-intel's graph as tools, and
    :data:`~code_intel.review.graph_tools.GRAPH_NOTE` says so, whatever the prompt, and every draw's calls are recorded.
    A draw that calls no tool is not asked again: its prompt already carries review_context's answer
    (:func:`code_intel.review.llm.review_context_block`).

    With :data:`EVENTS_ENV` set, each call's event stream is kept in that folder. With :data:`EXEC_ENV`, the model has a
    shell in *files*, then a folder, to run code in an environment the caller installed (:data:`CODEX_EXEC_NOTE`)."""
    calls = itertools.count(1)
    bin_dir = exec_bin()
    if isinstance(files, Path) != bool(bin_dir):  # never a shell by mistake
        raise TypeError("a model that runs code gets a folder, every other one a Head")

    def run(prompt: str, model: str, mcp: list[str] | None, tag: str) -> str:
        kept = os.environ.get(EVENTS_ENV)
        events = Path(kept, f"{tag}.jsonl") if kept else None
        if not isinstance(files, Path):
            return _without_a_shell(prompt, model, timeout=AGENT_TIMEOUT, head=files, mcp=mcp, events=events)
        speed = _speed()
        with tempfile.TemporaryDirectory(prefix="code-intel-review-codex-") as out, codex_env(speed=speed) as env:
            os.mkdir(zdotdir := os.path.join(out, "zdotdir"))  # empty: zsh reads no profile that could put another python first
            env |= {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "ZDOTDIR": zdotdir}
            return _codex_exec(
                model, prompt, cwd=files, out=out, env=env, timeout=AGENT_TIMEOUT, mcp=mcp, events=events, execute=True, speed=speed
            )

    def complete(prompt: str, model: str) -> str:
        if bin_dir:  # the model is always told where the interpreter is, also with a prompt of the user's own
            prompt += (CODEX_EXEC_NOTE if note else CODEX_EXEC_PATHS).format(bin=bin_dir)
        else:
            prompt += folder_tools.NOTE if note else ""
        if graph_tools is None:
            return run(prompt, model, None, f"{next(calls):03d}-1")
        from code_intel.review.graph_tools import GRAPH_NOTE

        prompt += GRAPH_NOTE  # also with a prompt of the user's own: the model is always told the tools are there
        draw = graph_tools.next_draw()
        text = run(prompt, model, graph_tools.overrides(draw), f"{draw:03d}-1")
        graph_tools.record(draw)
        return text

    return complete


def exec_bin() -> str:
    """The bin folder :data:`EXEC_ENV` names, as an absolute path ("" when unset). Raises :class:`NoBackend` when it
    holds no executable ``python``: the model would otherwise run whatever python its shell finds first."""
    raw = os.environ.get(EXEC_ENV) or ""
    if not raw:
        return ""
    bin_dir = os.path.abspath(raw)
    if not os.access(os.path.join(bin_dir, "python"), os.X_OK):
        raise NoBackend(f"{EXEC_ENV}={raw}: no executable python there; name the bin folder of an environment the head is installed in")
    return bin_dir


def _events(stdout: str) -> list[dict[str, object]]:
    """The events of a ``codex exec --json`` stream, in order."""
    events = []
    for line in (stdout or "").splitlines():
        with suppress(ValueError):
            events.append(json.loads(line))
    return [e for e in events if isinstance(e, dict)]


def _codex_use(events: list[dict[str, object]], model: str, speed: str = "") -> Use:
    """:class:`Use` of one ``codex exec --json``: its input count holds the cached tokens too, its output the thinking.
    It reports no cache writes on a ChatGPT login, also when it read from a cache: none is taken for "not said". A turn
    without its counts leaves the whole call without them. *speed*: the one that was asked for. Where the model has it not, codex asks without it and says so in
    an event. If it ever said that in other words, the price would be that of the speed, so too high and never too low."""
    turns = [_table(e.get("usage")) for e in events if e.get("type") == "turn.completed"]
    notes = [str(item.get("message")) for e in events if (item := _table(e.get("item"))).get("type") == "error"]
    lacks = speed if any("service tier" in note and "omitted" in note for note in notes) else ""
    speed = "" if lacks else speed

    def total(key: str) -> int | None:
        said = [count for turn in turns if (count := _tokens(turn, key)) is not None]
        return sum(said) if said and len(said) == len(turns) else None

    read, cached, output = total("input_tokens"), total("cached_input_tokens"), total("output_tokens")
    if read is None or cached is None or output is None:
        return Use(model, speed=speed, lacks=lacks)
    return Use(model, read, cached, total("cache_write_input_tokens") or None, output, speed=speed, lacks=lacks)


def last_agent_message(stdout: str) -> str:
    """The last agent message in a ``codex exec --json`` event stream ("" when there is none)."""
    for event in reversed(_events(stdout)):
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            return str(item["text"]).strip()
        msg = event.get("msg")
        if isinstance(msg, dict) and msg.get("type") == "agent_message" and msg.get("message"):
            return str(msg["message"]).strip()
    return ""
