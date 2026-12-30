"""A review by Codex with the code graph: one agent that searches the graph, in which the change is built already.

:mod:`code_intel.review.one_reader` does it, in a process of its own that ends with the review. Here it is started and waited for. Where the graph cannot be
built the agent gets the pull request alone, and that is said. Where the graph takes too long, or the program cannot even ask, nothing was sent, and the pull
request is asked about as in a review without a graph."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import fields
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NamedTuple

from code_intel.review import kept_answer
from code_intel.review.accepted import Accepted
from code_intel.review.after import one_row
from code_intel.review.backend import NO_ANSWER, on_the_error_output
from code_intel.review.issues import SAME_PLACE, SEVERITIES, UNGRADED, UNRANKED, Cite, Issue, as_one
from code_intel.review.price import Use
from code_intel.review.scratch import stop_waits
from pipeline.frameworks.context import language_for_path

if TYPE_CHECKING:
    from code_intel.review.already_there import Candidate
    from code_intel.review.model import Report

GRAPH_SECONDS = 120  # that the review waits for the graph: a large project takes so long the first time
_QUIET = 3  # of them, before it says what it waits for
ASKS = "asks the model"  # what the program says on its standard error right before it does
TELLS = "for the user: "  # before a line that is shown as it is
THERE = "the graph of the head is there"  # and when both graphs are built
BY_THE_AUTHOR = "the author"  # who took a point out, where the change or its description says that it is meant
#: Of a review that names nothing outside of the changed files. What it says was done, and claims no more than that.
NOTHING = "No issue found in the code checked around this pull request."
#: Seconds without a word, after which nobody waits any more. It says each step on its standard error and ends by itself after a quarter of an hour, so
#: this is for one that cannot even do that.
SILENT = 960
GRACE = 5  # seconds that it gets to end, when nobody waits for it any more


def not_checked(why: object) -> str:
    return f"The code around this pull request was not checked: {why}"


class Unasked(Exception):
    """The model was not asked, and why."""


class Unanswered(Exception):
    """The model was asked and gave no answer: why, and a note for each thing that the program noticed, which nobody checked. *examined*: as in :class:`Found`.
    *told*: what the report says in place of *why*, where that is for the error output alone."""

    def __init__(self, why: object, noticed: list[str], examined: dict[str, Any] | None = None, *, told: str = "") -> None:
        super().__init__(str(why))
        self.noticed, self.examined, self.told = noticed, examined, told or str(why)


class Found(NamedTuple):
    """What the review with the graph gave."""

    issues: list[Issue]
    certain: list[Issue]  # what the graph itself is certain of
    short: list[str]  # a line for each reason why there can be more
    around: str  # what was done around the change, for a review that names nothing there
    first: list[str]  # what stands above everything: that the change is too large for one review, and what was not read
    problems: list[str]  # a part of the change that nobody answered for
    notes: list[str]  # which files no question held
    repeated_code: tuple[Candidate, ...] = ()
    meant: tuple[Accepted, ...] = ()  # what the author did on purpose, with their words: listed apart, and a gate counts it
    examined: dict[str, Any] | None = (
        None  # what the checks and the graph say of the change, for the JSON; None: there was no graph, a check broke, or nobody reads it
    )
    unanswered: tuple[Issue, ...] = ()  # what the graph is certain of and the model gave no answer to: a gate counts it


class Around:
    """One review with the graph, at work from now on."""

    @classmethod
    def sees(cls, report: Report) -> bool:
        """Whether a file of the change is in a language that the graph has."""
        return any(language_for_path(path) for f in report.files for path in (f["path"], f["old_path"]) if path)

    @classmethod
    def of(
        cls,
        repo: Path,
        report: Report,
        model: str,
        cache: Path | None,
        says: str,
        source: str | None = None,
        rules_off: Sequence[str] = (),
        checks_only: bool = False,
        *,
        refresh: bool = False,
        with_checks: bool = True,
        decider: Sequence[str] = (),
    ) -> Around:
        """*says*: what the author writes about the change. *source*: where that stands, if it is to be checked against the change. *rules_off*: the rules
        whose findings the agent does not get to check. *checks_only*: ask nobody, for :meth:`checks`. *with_checks*: somebody reads what
        they say, so they run beside the agent, too, and the answer waits for them. *decider*: the user's program that holds each finding against what the author has said."""
        of = partial(kept_answer.key, repo, report, model, says, rules_off=rules_off, decider=decider)
        at = of() if cache is not None and not checks_only else None
        if cache is not None and at is not None and not refresh:
            if (kept := kept_answer.read(repo, cache, at.name)) is not None:
                return cls([], model, kept=kept)
        words = tempfile.NamedTemporaryFile("w", encoding="utf-8", errors="replace", suffix=".md")
        words.write(says)
        words.flush()
        more = [*([f"--source={source}"] if source is not None else []), *(f"--rules-off={rule}" for rule in rules_off)]
        more += ["--checks-only"] if checks_only else []
        more += [] if with_checks else ["--no-checks"]
        more += [f"--decider={json.dumps(list(decider))}"] if decider else []
        running = cls([*_command(repo, report, model, cache, Path(words.name)), *more], model, words)
        if cache is not None and at is not None:

            def save(said: dict[str, Any]) -> None:
                if said.get("cacheable") == at.observed and of() == at:
                    kept_answer.write(repo, cache, at.name, {name: value for name, value in said.items() if name != "examined"})

            running._save = save
        return running

    def __init__(
        self,
        command: list[str],
        model: str,
        words: IO[str] | None = None,
        *,
        kept: tuple[dict[str, Any], str] | None = None,
    ) -> None:
        self._model, self._words, self._began, self._late = model, words, time.monotonic(), ""
        self._kept = kept
        self._save: Callable[[dict[str, Any]], None] | None = None
        self.stats: dict[str, object] = {}
        if kept is not None:
            return
        here = str(Path(__file__).resolve().parents[2])  # this code-intel, first on its path
        env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [here, os.environ.get("PYTHONPATH", "")]))}
        self._errors, self._said = tempfile.TemporaryFile(), list[bytes]()
        # It ends when its input does: that is so however the review ends, also when it is killed. A group of its own, since a terminal sends
        # Ctrl-C to all of a group, and a second stop would come while it removes its folders.
        self._process = subprocess.Popen(
            command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors, process_group=0
        )
        self._watch = threading.Thread(target=self._read, daemon=True)
        self._watch.start()

    @property
    def reused(self) -> bool:
        return self._kept is not None

    def until_it_asks(self) -> None:
        """Wait until the model is asked. :class:`Unasked` when it is not: the program could not begin, or the graph is not there in time. It is ended then,
        so it cannot ask any more. Where an answer is there and nobody was asked, no file of the change can be read."""
        if self._kept is not None:
            return
        asks = ASKS.encode()
        while (
            asks not in self._steps()
            and not self._asks_nobody()
            and self._watch.is_alive()
            and time.monotonic() - self._began < GRAPH_SECONDS
        ):
            self._watch.join(0.05)
        if asks in self._steps():
            return
        if self._asks_nobody():
            self._late = "nobody was asked"
            self._stop()
            return
        late = self._watch.is_alive()
        self._stop()
        if asks not in self._steps() and (late or self._process.returncode):
            raise Unasked(_not_ready() if late else self._reason() or "the code graph could not be built")

    def found(self, calls: list[Use], say: Callable[[], None] = lambda: None) -> Found:
        """What was found. What it took goes to *calls*. :class:`Unanswered` where nobody read the pull request. *say* what is waited for, when the graph
        takes long."""
        if self._kept is None:
            self._wait(say)
            for line in self._lines(NO_ANSWER):  # the user does not see its error output
                on_the_error_output(line)
        try:
            said = self._kept[0] if self._kept is not None else self._answer()
            (issues, unread), (sure, more) = _issues(said["issues"]), _issues(said.get("certain") or [])
            unread += more
            if self._kept is None:
                calls.extend(Use(**use) for use in said["uses"])
        except Exception as exc:
            calls.extend(self._spent() or [Use(self._model)])  # it may have been billed, and nobody knows for how much
            examined = None
            with contextlib.suppress(Exception):
                told = json.loads(self._said[-1])
                self.stats = {"leads": _leads(told)}
                examined = told.get("examined")
            raise Unanswered(exc, self._noticed(), examined) from exc
        left, why = said.get("left"), [*filter(None, [self._late]), *(said.get("open") or [])]
        short = [f"The review was cut short, so there can be more: {left}"] if left else []
        short += [f"{unread} of the issues could not be read, so there are more"] if unread else []
        self.stats = {key: said.get(key) for key in ("seconds", "graph_seconds", "calls", "looked", "open", "unread", "steps")}
        self.stats["leads"] = _leads(said)
        if self._kept is not None:
            self.stats.update(seconds=0.0, graph_seconds=0.0, reused_from=self._kept[1])
        around = NOTHING if said.get("calls") else not_checked(why[0] if why else "the model asked the code graph nothing")
        repeated = ()
        if rows := said.get("repeated_code"):
            from code_intel.review.already_there import Candidate

            repeated = tuple(Candidate.from_dict(row) for row in rows)
        by_the_author = [row for row in said.get("dropped") or [] if row.get("by") == BY_THE_AUTHOR]
        meant = tuple(Accepted(issue, row["why"], row["at"]) for row in by_the_author for issue in _issues([row | {"why": ""}])[0])
        if self._save is not None and not self._late and not short:
            self._save(said)
        return Found(
            issues,
            sure,
            short,
            around,
            said.get("first") or [],
            said.get("problems") or [],
            said.get("notes") or [],
            repeated,
            meant,
            said.get("examined"),
            tuple(_issues(said.get("unanswered") or [])[0]),
        )

    def checks(self, say: Callable[[], None]) -> dict[str, Any] | None:
        """What code-intel's own checks say, from a program that asks nobody. *say* that they are waited for."""
        self._watch.join(_QUIET)
        if self._watch.is_alive():
            say()
        self._wait()
        return self._answer()["examined"]

    def _asks_nobody(self) -> bool:
        """Whether the answer is there and says so itself. One that failed says something as well."""
        return bool(self._said) and b'"steps": 0' in self._said[0]  # as it is written: a program that dies can leave half a line

    def told(self) -> list[str]:
        """What the user is to know before the answer is there: in how many parts a long change is read."""
        if self._kept is not None:
            return [f"Using the review made at {self._kept[1]} (nothing paid for this review)."]
        return [line.removeprefix(TELLS) for line in self._lines(TELLS)]

    def _lines(self, begin: str) -> list[str]:
        return [line for line in self._steps().decode(errors="replace").splitlines() if line.startswith(begin)]

    def end(self) -> None:
        """Nobody waits for it any more. A stop, such as a second Ctrl-C, waits until it is gone, with the file that has the author's words."""
        if self._kept is not None:
            return
        with stop_waits():
            self._stop()
            self._errors.close()
            if self._words is not None:
                self._words.close()

    def _stop(self) -> None:
        assert self._process.stdin is not None
        with contextlib.suppress(BrokenPipeError):
            self._process.stdin.close()  # which ends it, once it has removed its own folders
        try:
            self._process.wait(GRACE)
        except subprocess.TimeoutExpired:
            _kill_review(self._process.pid)
            self._process.wait()
        self._watch.join()

    def _steps(self) -> bytes:
        """What it has said on its standard error, read without moving the place where it writes."""
        return os.pread(self._errors.fileno(), os.fstat(self._errors.fileno()).st_size, 0)

    def _reason(self) -> str:
        """The last line that it said, where that is one: that it asks is none, nor is why a call failed, which is for the error output."""
        last = self._steps().decode(errors="replace").strip().rpartition("\n")[2]
        return "" if last == ASKS or last.startswith(NO_ANSWER) else last

    def _wait(self, say: Callable[[], None] = lambda: None) -> None:
        """Until it ends, or has said nothing for too long."""
        said, since, told = -1, time.monotonic(), False
        while self._watch.is_alive() and (now := time.monotonic()) - since < SILENT:
            if (size := os.fstat(self._errors.fileno()).st_size) != said:
                said, since = size, now
            if THERE.encode() not in self._steps():
                if not told and now - self._began >= _QUIET:
                    told = True
                    say()
            self._watch.join(0.1)

    def _read(self) -> None:
        assert self._process.stdout is not None
        with self._process.stdout as out:
            for line in out:
                self._said.append(line)

    def _noticed(self) -> list[str]:
        """What the program noticed by itself, from one that failed: it writes that all the same."""
        with contextlib.suppress(Exception):
            return [str(note) for note in json.loads(self._said[-1])["notes"]]
        return []

    def _spent(self) -> list[Use]:
        """What one that failed says that it took."""
        with contextlib.suppress(Exception):
            return [Use(**use) for use in json.loads(self._said[-1])["spent"]]
        return []

    def _answer(self) -> dict[str, Any]:
        if self._watch.is_alive():
            raise TimeoutError(f"the search said nothing for {SILENT} seconds")
        failed, last = self._process.wait(), self._said[-1] if self._said else b""
        if (
            failed and last and not self._late and (said := json.loads(last)).get("uses")
        ):  # it had written its answer, and broke off while it ended
            self._late = self._reason() or f"it ended with {failed}"
            return said
        if failed and not self._late:
            raise RuntimeError(self._reason() or f"it ended with {failed}")
        return json.loads(last)


def _not_ready() -> str:
    return f"the code graph was not ready after {GRAPH_SECONDS} seconds"


def _command(repo: Path, report: Report, model: str, cache: Path | None, says: Path) -> list[str]:
    # -P: modules come from the installation, never from the folder it starts in, which may be the one under review
    asked = ["--repo", str(repo), "--base", report.base_sha, "--head", report.head_sha, "--model", model, "--says", str(says)]
    return [sys.executable, "-P", "-m", "code_intel.review.one_reader", *asked, *(["--cache", str(cache)] if cache else [])]


def _leads(said: dict[str, Any]) -> list[dict[str, Any]]:
    """All that the program noticed by itself, and whether the model says that it holds: a note names this list where it has no room for each."""
    return [{key: row.get(key) for key in ("path", "line", "side", "what", "holds")} for row in said.get("leads") or []]


def _kill_review(pid: int) -> None:
    """The stopped review cannot reap its separate Git groups. End those owned groups too."""
    try:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGSTOP)  # no review worker can start a new group while it is being listed
        lines = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid=,pgid="], text=True, timeout=1).split("\n")
        children: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for line in filter(str.strip, lines):
            child, parent, group = map(int, line.split())
            children[parent].append((child, group))
        behind = [pid]
        while behind:
            for child, group in children.pop(behind.pop(), ()):
                behind.append(child)
                if child == group:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(group, signal.SIGKILL)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # The review's own group can still be stopped if the process table is unavailable.
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


def _issues(rows: list[Any]) -> tuple[list[Issue], int]:
    """The issues that :meth:`Issue.to_dict` wrote, and how many rows are none: one that cannot be read takes no other with it."""
    issues, unread = [], 0
    for row in rows:
        try:
            issues.append(_issue(row))
        except (KeyError, TypeError, ValueError, AttributeError):
            unread += 1
    return issues, unread


def _issue(raw: dict[str, Any]) -> Issue:
    """Nobody but the model that found it has looked at how well it is proven."""
    cites = {f.name for f in fields(Cite)} - {"line"}
    evidence = [Cite(line=_line(cite), **{k: v for k, v in cite.items() if k in cites}) for cite in raw.get("evidence") or ()]
    issue = Issue(UNRANKED, _text(raw, "path"), _line(raw), _text(raw, "what"), evidence, _text(raw, "fix"), _text(raw, "symbol"))
    if not issue.what:
        raise ValueError("an issue without a sentence")
    issue.source, issue.why, issue.side = _text(raw, "source") or issue.source, _text(raw, "why"), _text(raw, "side")
    issue.severity = severity if (severity := _text(raw, "severity")) in SEVERITIES else UNGRADED
    issue.severity_why, issue.how = _text(raw, "severity_why"), _text(raw, "how")
    issue.also, issue.author_says = [str(said) for said in raw.get("also") or ()], _text(raw, "author_says")
    issue.confidence = raw["confidence"] if isinstance(raw.get("confidence"), int) else None
    return issue


def _text(raw: dict[str, Any], key: str) -> str:
    said = raw.get(key) or ""
    if not isinstance(said, str):
        raise ValueError(f"{key} is no text")
    return said


def _line(raw: dict[str, Any]) -> int | None:
    return None if raw.get("line") is None else int(raw["line"])


def one_list(sure: list[Issue], said: list[Issue]) -> list[Issue]:
    """What the graph is certain of and what the model *said*: a row for each, and one for both where they name the same failure."""
    of: dict[int, Issue] = {}
    new = []
    for issue in said:
        # Two of the model's are two. And each row is compared as the graph wrote it: one that took another in cites its places.
        n = next((n for n, row in enumerate(sure) if n not in of and _is_the_same(row, issue)), None)
        if n is None:
            new.append(issue)
        else:
            of[n] = issue
    return [as_one(row, of[n]) if n in of else row for n, row in enumerate(sure)] + new


def _is_the_same(row: Issue, issue: Issue) -> bool:
    if not one_row(row, issue):
        return False
    broken = (issue.path, issue.line)
    if row.side == issue.side and _near((row.path, row.line), broken):
        return True
    cause = any(c.kind == "diff" and _near((c.path, c.line), (row.path, row.line)) for c in issue.evidence)
    return cause and any(_near((c.path, c.line), broken) for c in row.evidence)


def _near(one: tuple[str, int | None], other: tuple[str, int | None]) -> bool:
    return one[0] == other[0] and one[1] is not None and other[1] is not None and abs(one[1] - other[1]) <= SAME_PLACE
