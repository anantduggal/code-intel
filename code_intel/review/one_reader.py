"""The review as one run of a model that searches the code graph.

Who sees the fault of a pull request has to be the one who can look: the line that decides it often stands in no changed file. So the model gets the pull request
(:mod:`code_intel.review.alone`), and in the same run the graph's tools (:mod:`code_intel.review.graph_tools`), with which it can read
whatever a model with the project open to it could read. It asks as often as it wants, and what a review may cost ends it. What the program itself is certain of
stands below as leads. There is no question before or after it.

    python -P -m code_intel.review.one_reader --repo .. --base .. --head .. --model .. --out ..

It prints one JSON object. On its standard error it says each step, and "asks the model" right before it does: until then it can be ended at no cost. Exit 2: there is no
review, and the last line of the standard error says why; where the model was asked, the JSON names what the program noticed, not checked. It ends when its input is closed
(``--stays``: not). With ``--out`` codex keeps its own record of the run there, with the times, the tokens of each round and what it says of its thinking."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, NoReturn, TypeVar

from code_intel.advanced.budget import estimate_tokens
from code_intel.review import alone, author_rules, graph_tools, kept_answer, on_purpose
from code_intel.review.after import one_row
from code_intel.review.already_there import candidates
from code_intel.review.around import ASKS, TELLS
from code_intel.review.backend import CODEX_REVIEW_OFF, MOST_OF_AN_ANSWER, NoRun, _without_a_shell, codex_review_argv, head_of, why_it_ended
from code_intel.review.certain import certain
from code_intel.review.checks import Context, is_test_path
from code_intel.review.children import Children
from code_intel.review.describe import changed_outside_scope, code_line, parse, scope_words
from code_intel.review.engine import examined
from code_intel.review.flows import (
    AGAIN,
    CUT,
    FOR_WRITING,
    NOT_MEANT,
    SECONDS,
    WRITING,
    Flows,
    Unread,
    _apart,
    _checked,
    _effort,
    _finished,
    _how_it_ended,
    _joined,
    _keep,
    _late_questions,
    _lead,
    _listed,
    _opened,
    _without_what_was_handed_in_as_meant,
    graphs,
    leave_out_statements,
    left_after,
    look_around,
    main,
    named_by_the_reader,
    on_one_line,
    read_answer,
    statements_of,
)
from code_intel.review.graph_tools import Clock, GraphTools
from code_intel.review.issues import Cite, Issue, as_one
from code_intel.review.latency import DaemonWorkers, beside, wait_heard
from code_intel.review.llm import AT_ONCE, _answer_object, in_parts, unread_in
from code_intel.review.model import Report
from code_intel.review.price import Use
from code_intel.review.scratch import scratch_folder, stop_is_heard, stop_waits
from code_intel.review.snapshot import WORKTREE
from code_intel.review.sources import close_process_readers
from code_intel.review.start import MOST_LEADS, PLACES, Lead, altered, front, tried
from code_intel.review.too_large import Read, _says_the_same, is_too_large, most_lines, read_of, reader_weights
from code_intel.review.ways.links import Around, one_line
from code_intel.review.whole import patch_attributes, patches, room, split, unread_notices
from pipeline.build_memory import Loading, set_aside_to_the_end
from pipeline.doc_paths import is_docs

OFFERED = (graph_tools.CHANGES, "context", "callers", "search", "impact", graph_tools.FILES, graph_tools.FOUND)
MOST_RULED_OUT = 12
MOST_AWAY = 60  # files that are named where the change does not stand in the question whole

#: What stands below the pull request.
LOOK = """
## You are an agent: search the project
Above stand{above}; the number before a line is its place in the new file, b48 one in the old file. The whole project is open to you through code-intel's graph, which has this change built into it. You decide what to look at, and \
how often:{missing}
- changes(): what this change alters in the graph: each function, type and field that it adds, alters or takes away, who uses it, now and before, and what it uses besides. What is no code, such as a settings file, is not in it: search.
- context(symbol): the whole code of a function, class, constant or field, and what is around it; what is in a file; and any lines of any file ("shop/cart.py:120-180"), also as they \
were before the change ("shop/cart.py:b120-180").
- callers(symbol): everybody who uses it, with the text of each place, who reads a field and who sets it, too.
- search(pattern, path): each line of any file that matches a regular expression, with the function around it.
- impact(symbol, direction): what it reaches, by steps.
- files(path): which files there are, below a folder or by a pattern.
- found({{path, line, what, severity, confidence, new, evidence, meant}}): hands in an issue, each by itself and as soon as it is proven, beside your next questions. It is the only way: your answer names none. \
In a script: tools.mcp__{server}__found({{path: .., line: .., what: .., ..}}).
In context and callers symbol can be a list of up to {most}. Lines asked for by number come whole, {place_lines} at once; one of more than 1,000 characters is cut and says what gives the rest.
You need not list the tools. In each round ask all that you can side by side, in one script like this. EVERY script begins with its first line as it stands here: \
without it, or with less in it, the middle of what you asked for is thrown away, and it is paid all the same. To read less, ask for less.
// @exec: {{"yield_time_ms": 60000, "max_output_tokens": {whole}}}
const asked = [
  tools.mcp__{server}__changes({{}}),
  tools.mcp__{server}__context({{symbol: ["Cart.total", "shop/cart.py:120-180"]}}),
];
for (const one of await Promise.allSettled(asked)) text(one.value ? one.value.content[0].text : String(one.reason));
All that you read may be {reads:,} tokens together, all above in it, and each round takes a 25th of what was read by then: each answer says what is left.

Work like this:
1. changes() first, and beside it what you know already that you need.
2. Follow each thing that it names, and each condition, value and call that is new. Who sets or sends what it tests, and which of these cases does it forget? Who gets what it gives, and what do they \
take for granted that is not so any more? Open the code that decides it, and go on from there until you know. Look, do not guess. What you find out about a library that is not in the project, say as a \
condition.
3. Before you write, go through the change once more with all that you have seen: which case can reach this code that nobody handles?
An issue that you found and that the author says is wanted, in the description or in a comment that the change brings, is handed in, too, always, also what the rules at the beginning let go because the description says it is intended. \
What the author wants and nobody is harmed by is none. Where their words say that the program does this very thing now, they go into meant, copied \
letter by letter: the program looks them up, and it is no issue of the review then. Hand it in without meant, as any other issue, where the words name only what was rewritten, or call it meant, known or tested; where it is a \
fault inside of what is meant; where somebody gets at what is not theirs, a secret gets out or data is lost.
{leads}
What is an issue, and what each of its fields holds, is as said at the beginning. When all that you found is handed in with found(..), your answer is one JSON object and nothing else: \
{{"issues": [], "withdrawn": ["<file>:<line of an issue that you handed in and that did not hold> <its first words>"], "ruled_out": [..]}}. "ruled_out": what you took for a bug and dropped, for the code shows that it does not happen, and never for the word of the author or \
a test; at most {ruled_out}, each with the line that decided it: {{"at": "<file>:<line>", "what": "<half a sentence>", "why": "<half a sentence>", "by": "<file>:<line>"}}.{answers}"""
#: Where the program is certain of something.
LEADS = """
What code-intel noticed by itself stands here, each with its places. Look at each of them: what does the code there take for granted, and is it still so? Where one holds, an issue of yours says it.

{rows}
"""
LEADS_FORM = """ And one more, "leads", with a row for each of code-intel's: [{"n": <its number>, "holds": <true when something goes wrong now at its places, false when the code is \
right at all of them>, "fits": [<where it holds: "<file>:<line>" of each of its places where the code is right all the same>], "at": "<file>:<the line that shows it>", "code": "<that line, letter \
by letter>", "why": "<one sentence>", "issue": "<where it holds: "<file>:<line>" of the issue that says it>"}]."""


_T = TypeVar("_T")
#: Seconds that a review waits, when the agent is through, for what is still being looked up beside him.
LAST_LOOK = 5
SAYS_EVERY = 60  # seconds
NOT_KNOWN = "what the change alters in the graph was not looked up to its end before the agent was through"
NOT_COMPARED = "Nobody has looked whether the project has some of the new code already: the agent was through before"


class LookUp:
    """Run lookups in order beside the agent. Stopping cancels queued work and ends owned Git reads."""

    def __init__(self, children: Children) -> None:
        self._children = children
        self._asked: list[Future[Any]] = []
        self._pool = DaemonWorkers(1)

    def submit(self, look: Callable[..., _T], *of: object) -> Future[_T]:
        self._asked.append(future := self._pool.submit(partial(self._children.call, look, *of)))
        return future

    def end(self, seconds: float = 0, last: Future[Any] | None = None) -> None:
        """Give normal lookups their grace. Once stopped, wait for owned scratch to be removed."""
        try:
            if not wait_heard([one for one in self._asked if one is not last], seconds).not_done and last is not None:
                wait_heard([last])
        finally:
            with stop_waits():
                self._children.stop()
                self._pool.shutdown(cancel_futures=True, timeout=0.1)
                self._children.wait_for_scratch()


def is_there(future: Future[Any]) -> bool:
    """Whether it was looked up, or failed by itself, and was not ended."""
    return future.done() and not future.cancelled() and not isinstance(future.exception(), SystemExit)


class NothingToRead(Exception):
    """No file of the change can be read: a program wrote each of them, and none has room in a question."""


@dataclass
class Run:
    """What one run of the model gave."""

    answer: str
    issues: list[Issue]
    use: Use
    calls: list[dict[str, Any]] = field(default_factory=list)
    left: str = ""  # why it had to end before it was through
    is_ended: bool = False  # it came to no answer, or to one that nobody can read to its end: what else it would have found nobody knows
    complete: bool = False


@dataclass(kw_only=True)
class _Scope(Lead):
    """The author’s words need a different answer from a claim about the graph."""

    docs: bool


def _question(ctx: Context | None, text: str, leads: Sequence[Lead], missing: Collection[str]) -> tuple[str, int, int]:
    """The question with all that an agent who can look gets besides the pull request; how many tokens it has, and how many the reader may read with it. *missing*: the
    files of the change that do not stand in it whole."""
    size = estimate_tokens(text)
    if ctx is None:
        return text, size, size
    # what this run may cost is what a whole review may, also where it reads one part of three: with less it could not look around. The question is paid for like all that is
    # read, and there is one answer
    reads = size + int(left_after(size) * (1 - FOR_WRITING))
    away = [path for path in missing if not (is_test_path(path) or is_docs(path))]
    scopes = [lead for lead in leads if isinstance(lead, _Scope)]
    graph = leads[: len(leads) - len(scopes)]
    questions = LEADS.format(rows=_listed(ctx, graph)) if graph else ""
    answers = LEADS_FORM if graph else ""
    if scopes and not graph:
        questions = "\n## LEADS\n"
    for n, scope in enumerate(scopes, len(graph) + 1):
        subject = "documentation" if scope.docs else "tests"
        operation = "code operation outside documentation" if scope.docs else "non-test operation"
        questions += f"{n}. {scope.what}\n"
        answers += (
            f' For the description lead, include this row in "leads" for either verdict, without a separate issue or found call: '
            f'{{"n": {n}, "quote": "<complete sentence verbatim from the description>", '
            '"why": "<name every item the author says changed, explain what only covers, then compare with the cited operation>", '
            f'"at": "<file:line for added or file:bLINE for removed>", "code": "<exact changed {operation}>", '
            f'"holds": <true only if the author limits the entire patch to {subject} and the cited operation contradicts that limit, otherwise false>}}.'
        )
    asked = text + LOOK.format(
        most=graph_tools.MOST_AT_ONCE,
        place_lines=graph_tools.MAX_PLACE_LINES,
        whole=MOST_OF_AN_ANSWER,
        server=graph_tools.SERVER.replace("-", "_"),
        reads=reads,
        above="s only the diff, with three lines around each change; the function around a change you open yourself, all that you need at once: "
        'context(["shop/cart.py:120-180", ..])'
        if "## The other parts of this change\n" in text
        else " only the diff and the code around each change",
        missing=f"\n(The change is too large to stand above whole. Open yourself what is missing of {', '.join(away[:MOST_AWAY])}"
        f"{f' and {len(away) - MOST_AWAY} more files' if len(away) > MOST_AWAY else ''}.)"
        if away
        else "",
        ruled_out=MOST_RULED_OUT,
        leads=questions,
        answers=answers,
    )
    asked = on_one_line(ctx, asked)
    return f"{asked}\n", estimate_tokens(asked), reads


def _said_alone(asked: str, model: str, seconds: float, out: Path | None, stopped: Children) -> str:
    """The answer of one call of the model that has no tools. *out*: a folder that keeps the question, the answer, the events and codex's own record."""
    begun = time.monotonic()
    _keep(out, "question.txt", asked)
    with tempfile.TemporaryDirectory(prefix="code-intel-review-rules-") as folder:
        events, record = (out / "events.jsonl", out / "record") if out is not None else (Path(folder, "events.jsonl"), None)
        answer = _without_a_shell(
            asked,
            model,
            timeout=lambda: 0 if stopped.is_set() else begun + seconds - time.monotonic(),
            mcp=_effort(model),
            events=events,
            record=record,
        )
    _keep(out, "answer.txt", answer)
    return answer


def _for_the_rules(ctx: Context, pieces: Sequence[author_rules.Piece], change: str, model: str) -> str:
    """The question for the rules that the author's words are."""
    return on_one_line(ctx, author_rules.question(pieces, alone.numbered(change), room(model)))


class _AuthorRules:
    """The rules that the author's words are (:mod:`code_intel.review.author_rules`), made beside the readers, and what they block of the findings in the end."""

    def __init__(self, decider: Sequence[str], model: str, seconds: float, out: Path | None, stopped: Children, scratch: Path) -> None:
        self._decider, self._model, self._seconds, self._stopped, self._scratch = decider, model, seconds, stopped, scratch
        self._out, self._folder = out, out and out / "author-rules"
        self.said = author_rules.Said()

    def write(self, ctx: Context | None, says: str, change: str) -> None:
        """The rules, by one call, and then two that say which of them may block, each blind to the other."""
        said = self.said
        if ctx is None:
            said.not_held = "there is no code graph, so nobody knows which words the change adds"
            return
        try:
            said.pieces = author_rules.pieces_of(ctx, says)
            if said.pieces:
                said.take(self._ask("writer", _for_the_rules(ctx, said.pieces, change, self._model)))
        except Exception as exc:  # noqa: BLE001 -- told: without rules every finding stands
            self._stopped.check()
            said.why = _how_it_ended(exc, False)
        for n in range(2) if said.rules else ():
            try:
                said.hear(n, self._ask(f"reader{n + 1}", said.packet()))
            except Exception as exc:  # noqa: BLE001 -- told: without both of them no rule blocks
                self._stopped.check()
                said.none_may = f"one of the two who say which can gave no answer ({_how_it_ended(exc, False)})"

    def _ask(self, who: str, asked: str) -> str:
        begun, use = time.monotonic(), Use(self._model)
        _say(ASKS)
        try:
            answer = _said_alone(asked, self._model, self._seconds, self._folder and self._folder / who, self._stopped)
            use = getattr(answer, "use", None) or use
            return answer
        finally:
            self.said.uses.append(use)
            self.said.seconds[who] = time.monotonic() - begun

    def leave_out(self, found: Flows, report: Report, says: str) -> None:
        """Take out what the author has said already: what the reader handed in with the author's words, and what a rule blocks. Of a finding that several statements are each is held
        by itself, and only the one goes of which the author speaks: the others stay the finding, with their own words and grade. Nothing else changes, whatever the decider does."""
        said = self.said
        statements = statements_of(found)
        # one more than there are statements: the rules are read once, however few findings stand below them
        until = time.monotonic() + min(author_rules.EACH * (len(statements) + 1), author_rules.MOST)
        kept = defaultdict[str, str](str)  # what went in and what came, of both orders

        def keep(name: str, text: str) -> None:
            kept[name] += text if text.endswith("\n") or not text else f"{text}\n"  # who is ended can leave half a line
            _keep(self._folder and self._folder / "decider", name, kept[name])

        def ask(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
            begun, asked = time.monotonic(), rows[0]["questions"]
            how = (
                "words that the reader named"
                if [*asked] == ["guard"]
                else "words alone"
                if "said" in asked
                else "rules in the other order"
                if "guard" in asked
                else "rules in full"
                if "which 1" in asked
                else "rules"
            )
            seconds = (until - begun) * (1 if "said" in asked else author_rules.FIRST)
            with _says_on(f"holds {len({row['id'].partition(' ')[0] for row in rows})} findings against the author's {how}"):
                answers = author_rules.decide(self._decider, rows, scratch=self._scratch, seconds=seconds, keep=keep)
            said.seconds["decider"] = said.seconds.get("decider", 0) + time.monotonic() - begun
            return answers

        try:
            look_around(report, [part for issue in found.issues for part in issue.parts])
            blocked = said.hold(statements, ask, {} if said.not_held else named_by_the_reader(statements, report, says))
            self._note_the_merged(found.issues)
            words = {
                n: one if isinstance(one, on_purpose.Words) else on_purpose.Words(said.findings[n]["at"], one.quote, rule=str(one))
                for n, one in blocked.items()
            }
            leave_out_statements(found, report, statements, words)
        except Exception as exc:  # noqa: BLE001 -- told, and every finding stands
            said.not_held = f"{type(exc).__name__}: {exc}"
            found.notes.append(f"The findings were not held against the author's rules ({said.not_held})")
            return
        said.pass_by([one.to_dict() for one in found.certain], "code-intel itself is certain of it")
        found.notes.append(said.sums())

    def _note_the_merged(self, issues: Sequence[Issue]) -> None:
        """The record says which statements are one finding together."""
        begins = 0
        for many in (len(issue.parts or [issue]) for issue in issues):
            for n in range(begins, begins + many) if many > 1 else ():
                self.said.findings[n]["merged"] = {
                    "with": [other + 1 for other in range(begins, begins + many) if other != n],
                    "statement": n - begins + 1,
                    "of": many,
                }
            begins += many

    def keep(self) -> None:
        """The record: every piece, every rule and every finding with what decided it."""
        _keep(self._out, "author-rules.json", json.dumps(self.said.to_dict(), indent=1))


def _run(
    report: Report,
    repo: Path,
    text: str,
    leads: Sequence[Lead],
    model: str,
    seconds: float,
    out: Path | None,
    changes: Callable[[], str],
    missing: Collection[str],
    stopped: Children,
) -> Run:
    """Ask once. *changes*: what the change alters in the graph, for when the agent asks for it. *missing*: the files that do not stand in the question whole. *out*: a folder that keeps the question, each call, the events, the answer and codex's own record. *stopped*: nobody waits for the answer any more, so the model's program is ended."""
    asked, size, reads = _question(report.context, text, leads, missing)
    keep = partial(_keep, out)
    keep("question.txt", asked)
    with GraphTools(report, repo, OFFERED, Clock(seconds, reads, size, AGAIN), changes) as tools:
        draw = tools.next_draw()
        summary = ['model_reasoning_summary="detailed"'] if out is not None else []  # it alters no question
        mcp = [*(tools.overrides(draw) if report.context is not None else []), *_effort(model), *summary]
        keep(
            "codex.json",
            json.dumps({"argv": codex_review_argv(model, "answer.txt", mcp), "off": CODEX_REVIEW_OFF, "shell": False}, indent=1),
        )
        begun, is_cut, whole = time.monotonic(), False, False
        ended: Exception | None = None
        use: Use | None = None

        def time_left() -> float:
            if stopped.is_set():
                return 0
            left = tools.left(draw)
            return (begun + seconds - time.monotonic() if left is None else left) + WRITING

        tools.on_call = lambda: _say("a question answered")
        _say(ASKS)
        try:
            events, record = (out / "events.jsonl", out / "record") if out is not None else (tools.events, None)
            tools.listen(draw, events)
            answer = _without_a_shell(asked, model, timeout=time_left, mcp=mcp, events=events, record=record)
            keep("answer.txt", answer)
            use = getattr(answer, "use", None)
            said, is_cut, parsed, whole = _finished(answer)
            issues = read_answer(said, report, repo, model, tools.issues.get(draw, ()), parsed=parsed)
        except Exception as exc:
            ended = exc
            keep("ended.txt", f"{type(exc).__name__}: {exc}\n")
            if not tools.issues.get(draw):
                raise NoRun(_how_it_ended(exc, False), use or Use(model)) from exc
            said = '{"issues": []}'
            issues = read_answer(said, report, repo, model, tools.issues[draw])  # what it had handed in by then
        finally:
            calls = list(tools.asked.get(draw, []))
            keep("calls.json", json.dumps(calls, indent=1))
    questions = [call for call in calls if call["tool"] != graph_tools.FOUND]
    left = _how_it_ended(ended, True) if ended is not None else CUT if is_cut else ""
    complete = (
        ended is None
        and whole
        and not is_cut
        and not _late_questions(questions)
        and not any(call.get("not_shown") or "could not answer:" in call["first"] for call in questions)
    )
    return Run(said, issues, use or Use(model), questions, left or _late_questions(questions), bool(left), complete)


def _say(what: str) -> None:
    from code_intel.review.flows import say  # as the module holds it at that moment: who listens can put another one there

    say(what)


@contextmanager
def _says_on(what: str) -> Iterator[None]:
    """Say what goes on, and once more from time to time: who waits for this program takes one that says nothing for long for one that hangs (:data:`code_intel.review.around.SILENT`)."""
    over = threading.Event()

    def go_on() -> None:
        while not over.wait(SAYS_EVERY):
            _say(f"still {what}")

    _say(what)
    says = threading.Thread(target=go_on, daemon=True)
    says.start()
    try:
        yield
    finally:
        over.set()
        says.join()


def review(
    repo: Path,
    base: str,
    head: str,
    model: str,
    *,
    says: str = "",
    cache: Path | None = None,
    seconds: float = SECONDS,
    out: Path | None = None,
    strict: bool = False,
    source: str | None = None,
    rules_off: Collection[str] = (),
    with_checks: bool = True,
    decider: Sequence[str] = (),
    loading: Loading = nullcontext,
) -> Flows:
    """The review. Where the graph cannot be built, the model has the pull request alone, and that is told. *source*: where what the author *says* stands,
    if it is to be checked against the change. *rules_off*: the rules whose findings the agent does not get to check. *with_checks*: somebody reads what
    code-intel's own checks say of the change, so they run beside the agent and are waited for. They alone ask who is dead in the project: without them
    nobody looks for that, and the agent begins sooner. *decider*: the user's program with which what the author has said already is left out of the findings
    (:mod:`code_intel.review.author_rules`). *loading*: see :func:`code_intel.review.flows.graphs`."""
    begun, stopped, failed = time.perf_counter(), Children(), list[str]()
    known: dict[str, Any] = {}
    with (
        scratch_folder() as scratch,
        ExitStack() as end,
        stopped,
        beside(stopped, AT_ONCE) as pool,
    ):  # who asks the graph ends before it goes

        def at_once(report: Report, change: str) -> None:
            if report.head_sha == WORKTREE:
                report.tree = head_of(repo, WORKTREE, scratch)
            known.update(report=report, change=change)
            if change.strip() and not split(repo, report.head_sha, change, room(model)).parts:
                # A move to a generated name can still carry code that the base used.
                if not any(file.old_path and file.new_path and file.old_path != file.new_path for file in patches(change)):
                    raise NothingToRead

        why = ""
        try:
            report, _ = end.enter_context(graphs(repo, base, head, cache, at_once, judged=with_checks, loading=loading))
        except NothingToRead:  # nobody is asked, so nobody waits for the graphs
            report = known["report"]
        except Exception as exc:
            if strict or not known:
                raise
            report, why = (
                known["report"],
                f"the code graph could not be built, so the model could not look around ({type(exc).__name__}: {exc})",
            )
        graph_seconds, change, ctx = time.perf_counter() - begun, known["change"], report.context
        if not change.strip():
            return Flows([], [], 0.0, 0, [])
        if strict and report.not_in_graph:
            raise ValueError(f"nobody was asked: {'; '.join(report.not_in_graph)}")
        read, sure, leads, asked, links = _asked(repo, report, change, says, model, failed, rules_off)
        for line in in_parts(asked.whole, model):
            _say(TELLS + line)
        seen = LookUp(stopped)  # while the agents read the diff: once, and then written down for each of them
        end.callback(seen.end)
        of = seen.submit(lambda: front(ctx, links) if ctx is not None else None)
        renamed = {one.new_path: one.old_path for one in ctx.diff.files} if ctx is not None else {}

        def changes(own: list[str]) -> str:
            """What the change alters, but for what stands in the parts of the others alone."""
            others = {path for paths in asked.whole.paths for path in paths} - set(own)
            others.update(read.excluded)
            others |= {old for path in others if (old := renamed.get(path))}
            return altered(ctx, there, without=others) if ctx is not None and (there := of.result()) is not None else ""

        said = [seen.submit(changes, paths) for paths in asked.whole.paths]
        repeated = seen.submit(lambda: candidates(ctx) if ctx is not None else [])

        def checks() -> dict[str, Any]:
            return examined(report, parse(says, source) if source is not None else None, rules_off)

        checked = seen.submit(checks) if with_checks and ctx is not None else None  # the last: no answer to the agent waits for it

        def checks_say(seconds: float) -> dict[str, Any] | None:
            """The end of what is looked up beside the agents, which has some *seconds* more. The checks are waited for to their end, as in every other review:
            a list that is there now and then is of no use. Of one that ends with an error there is that alone."""
            seen.end(seconds, checked)
            broken = list[str]()
            say = None if checked is None else tried(broken, checked.result if is_there(checked) else checks, None)
            return {"not_seen": broken} if broken else say

        def run(n: int) -> Run | Exception:
            stopped.check()
            folder = out if out is None or len(asked.texts) == 1 else out / f"part{n + 1}"
            try:
                return _run(
                    report,
                    repo,
                    asked.texts[n],
                    leads if n == 0 else [],
                    model,
                    seconds,
                    folder,
                    said[n].result,
                    list(read.unread),
                    stopped,
                )
            except NoRun as exc:  # told: what the other parts found stands
                return exc
            except Exception as exc:  # noqa: BLE001 -- the same
                return RuntimeError(_how_it_ended(exc, False))

        rules = _AuthorRules(decider, model, seconds, out, stopped, scratch) if decider else None
        running = [pool.submit(run, n) for n in range(len(asked.texts))]
        ruled = [pool.submit(rules.write, ctx, says, read.text)] if rules is not None else []
        wait_heard(running)
        wait_heard(ruled)
        runs = [future.result() for future in running]
        for one in ruled:
            one.result()
        done = [one for one in runs if isinstance(one, Run)]
        if runs and not done:
            if rules is not None:
                rules.keep()
            rows = _checked(None, leads[: len(sure)], None, sure)
            notes = [*read.scope_notes(), *_apart([], rows, ctx, change)]
            raise Unread(
                [one for one in runs if isinstance(one, Exception)],
                rows,
                notes,
                [*_spent(runs), *(rules.said.uses if rules is not None else ())],
                checks_say(0),
                unread=read.scope_unread(),
            )
        said_of_it = checks_say(LAST_LOOK)
        there = (
            tried(failed, of.result, None) if is_there(of) else None
        )  # what the agent heard of a search that failed whoever reads the review hears, too
        for one in said if there is not None else ():
            tried(failed, one.result, "") if is_there(one) else failed.append(NOT_KNOWN)
        failed += there.failed if there is not None else [] if is_there(of) else [NOT_KNOWN]
        found = _found(report, repo, read, asked, runs, done, sure, leads, [*([why] if why else []), *failed], says)
        if rules is not None:
            rules.leave_out(found, report, says)
            rules.keep()
            found.uses, found.steps = [*found.uses, *rules.said.uses], found.steps + len(rules.said.uses)
        elif ctx is not None:
            _without_what_was_handed_in_as_meant(found, ctx, says)
        found.repeated_code = tried(found.open, repeated.result, []) if is_there(repeated) else []
        found.notes += [] if is_there(repeated) else [NOT_COMPARED]
        found.examined = said_of_it
        if (
            ctx is not None
            and not report.not_in_graph
            and not set(found.open).difference(found.first, unread_notices(asked.whole.unread))
            and all(not snap.refused and not snap.graph.unanswered for snap in (ctx.bix.snap, ctx.hix.snap))
            and is_there(repeated)
            and not any(note.startswith(NOT_MEANT) for note in found.notes)
            and cache is not None
            and out is None
            and (rules is None or rules.said.is_whole)
            and bool(runs)
            and all(isinstance(run, Run) and run.complete for run in runs)
        ):
            try:
                files = kept_answer.observed_files(ctx.hix.snap.root, ctx.hix.snap.files) if report.head_sha == WORKTREE else ""
            except OSError:
                pass
            else:
                found.cacheable = kept_answer.observed(change, files)
                found.cache_inputs = [snap.asked.to_json() for snap in (ctx.bix.snap, ctx.hix.snap)]
    found.seconds, found.graph_seconds = time.perf_counter() - begun, graph_seconds
    return found


def _asked(
    repo: Path, report: Report, change: str, says: str, model: str, failed: list[str], rules_off: Collection[str] = ()
) -> tuple[Read, list[Issue], list[Lead], alone.Questions, Around | None]:
    """What is read of the *change*, what the program is certain of, that as leads, and the question; and the links of the change, where they
    choose what is read. What else the graph knows of it is looked up while the agent reads."""
    ctx, most = report.context, most_lines(repo)
    files = patches(change)
    before, after = patch_attributes(repo, report.base_sha, report.head_sha, files)
    sources = (
        alone.scope_files(repo, report)
        if any(path and path.endswith(".md") for file in files for path in (file.old_path, file.new_path))
        else None
    )
    filtered, excluded = alone.scoped_patches(files, before, after, source=sources)
    too_large = bool(filtered) and is_too_large(filtered, {}, most)
    if too_large and ctx is not None:
        layout = _says_the_same(ctx, excluded, same_path_only=True)
        if layout:
            filtered, excluded = alone.scoped_patches(files, before, after, layout, source=sources)
            too_large = bool(filtered) and is_too_large(filtered, {}, most)
    scope_filtered = bool(filtered)
    if scope_filtered:
        # Every retained patch has a human-authored side, including cross-scope moves.
        tools = {}
    else:
        filtered, excluded = change, {}
        tools = after
        too_large = is_too_large(filtered, tools, most)
    unfiltered_too_large = bool(excluded) and is_too_large(change, after, most)
    links = tried(failed, lambda: Around(ctx), None) if ctx is not None and too_large else None
    read = read_of(filtered, tools, most, ctx, links, scope_filtered=scope_filtered) if too_large else Read(filtered)
    read.excluded = excluded
    sure = tried(failed, lambda: certain(ctx, rules_off), [])[:MOST_LEADS] if ctx is not None else []
    readers = None
    if excluded:
        unfiltered = change
        if unfiltered_too_large:
            weights = tried(failed, lambda: reader_weights(ctx), {}) if ctx is not None and links is None else None
            unfiltered = read_of(change, after, most, ctx, links, weights=weights).text
        readers = alone.reader_count(repo, report, unfiltered, says, model, after) or None
    asked = alone.questions(repo, report, read.text, says, model, filtered=bool(excluded), tools=tools, readers=readers)
    leads = [_lead(issue) for issue in sure]
    if ctx is not None and "description-contradiction" not in rules_off:
        for docs in (False, True):
            if not scope_words(says, docs=docs):
                continue
            paths = changed_outside_scope(ctx, docs=docs)
            if not paths:
                continue
            places = [(p, min(ctx.added_by_file.get(p) or ctx.removed_by_file[p])) for p in paths]
            where = ", ".join(f"{p}:{'' if ctx.added_by_file.get(p) else 'b'}{line}" for p, line in places[:PLACES])
            subject = "documentation" if docs else "tests"
            guidance = (
                "A quoted example, a denial, a purpose or a docs: title alone does not say so. Test code counts as code. "
                if docs
                else "Several kinds of tests still count as tests. A reason for changing them is not another edit. "
                "A purpose, a denial or a test title alone does not say so. "
            )
            leads.append(
                _Scope(
                    f"Does the author say this entire patch changes only {subject}? Read the whole list governed by ‘only’. "
                    f"If it includes anything besides {subject}, answer false even if the code differs from the description in another way. "
                    f"{guidance}Check the changes outside {subject} at {where}",
                    places,
                    docs=docs,
                )
            )
    return read, sure, leads, asked, links


def _scope_answer(second: Flows, rows: object, ctx: Context, lead: _Scope, n: int, says: str) -> None:
    """A description question is not a graph assertion. Neither verdict counts without both sources."""
    if not isinstance(rows, list):
        return
    answers = [r for r in rows if isinstance(r, dict) and type(r.get("n")) is int and r["n"] == n]
    if len(answers) != 1:
        return
    row = answers[0]
    holds, quote, why = row.get("holds"), row.get("quote"), row.get("why")
    if (
        not isinstance(holds, bool)
        or quote not in scope_words(says, docs=lead.docs, title=not holds)
        or not isinstance(why, str)
        or not why.strip()
    ):
        return
    at, code = row.get("at"), row.get("code")
    if not isinstance(at, str) or not isinstance(code, str) or not code_line(code):
        return
    path, _, number = at.rpartition(":")
    old = number.startswith("b")
    number = number.removeprefix("b")
    if not number.isascii() or not number.isdigit() or len(number) > 9 or path not in {p for p, _ in lead.places}:
        return
    line = int(number)
    changed = ctx.removed_by_file if old else ctx.added_by_file
    if line not in changed.get(path, ()) or (ctx.base if old else ctx.head).line(path, line).strip() != code.strip():
        return
    side = "LEFT" if old else ""
    second.leads.append(
        {
            "n": n,
            "by": "program",
            "path": path,
            "line": line,
            "side": side,
            "symbol": "",
            "what": quote,
            "holds": holds,
            # The graph formatter resolves at and places in the head. Base citations live on the issue and the sided lead.
            "at": "" if old else at,
            "why": why,
            "issue": at if holds else "",
            "places": [] if old else [{"at": at, "holds": holds}],
        }
    )
    if holds:
        subject = "documentation" if lead.docs else "tests"
        second.issues = _once(
            second.issues,
            [
                Issue(
                    "minor",
                    path,
                    line,
                    f"The description says “{quote}” but changes code outside {subject}. {why}",
                    [Cite("diff", code, path, line, side=side)],
                    "Describe the code change.",
                    side=side,
                    severity="low",
                )
            ],
        )


def _found(
    report: Report,
    repo: Path,
    read: Read,
    asked: alone.Questions,
    runs: Sequence[Run | Exception],
    done: Sequence[Run],
    sure: list[Issue],
    leads: Sequence[Lead],
    open_: list[str],
    says: str,
) -> Flows:
    """One list of what the runs gave."""
    problems, notes = unread_in(asked.whole, [[one.answer if isinstance(one, Run) else one for one in runs]], why_it_ended)
    for one, paths in zip(runs, asked.whole.paths, strict=True):
        if isinstance(one, Run) and one.is_ended:  # else a gate opens for what nobody read to its end
            of = "" if len(runs) == 1 else f"{', '.join(paths)}: "
            problems.append(f"not read to the end: {of}{one.left}")
    said = _answer_object(runs[0].answer) if runs and isinstance(runs[0], Run) else {}
    issues = list[Issue]()
    for one in done:
        issues = _once(issues, one.issues)
    second = Flows(issues, [], 0.0, sum(len(one.calls) for one in done), [*(one.use for one in done), *_spent(runs)])
    second.answer = done[0].answer if done else ""
    second.left = "; ".join(
        one.left if len(runs) == 1 else f"who read {_some(paths)}: {one.left}"
        for one, paths in zip(runs, asked.whole.paths, strict=True)
        if isinstance(one, Run) and one.left and not one.is_ended
    )
    second.open = [second.left] if second.left else []
    rows = said.get("leads")
    second.leads = [row | {"by": "program"} for row in _checked(rows, leads[: len(sure)], report.context, sure)]
    if report.context is not None:
        for n, lead in enumerate(leads[len(sure) :], len(sure) + 1):
            if isinstance(lead, _Scope):
                _scope_answer(second, rows, report.context, lead, n, says)
    second.looked = len({place[0] for one in done for place in _opened(report, one.calls)}) if report.context is not None else 0
    found = _joined(read, asked.whole, second, sure, report, open_, problems, notes)
    found.steps, found.ruled_out = len(runs), _ruled_out(done)
    return found


def _some(paths: Sequence[str], most: int = 5) -> str:
    return ", ".join(paths[:most]) + (f" and {len(paths) - most} more files" if len(paths) > most else "")


def _once(one: Sequence[Issue], other: Sequence[Issue]) -> list[Issue]:
    """What the readers of two parts found, as one list. What both name in the very same line is one issue, with the words of both: a place outside of the change can hang on
    each part. Two of one reader are two."""
    left, out = list(other), list[Issue]()
    for issue in one:
        there = (issue.path, issue.side, issue.line) if issue.line is not None else None
        n = next((n for n, twin in enumerate(left) if (twin.path, twin.side, twin.line) == there and one_row(issue, twin)), None)
        out.append(issue if n is None else as_one(issue, left.pop(n)))
    return out + left


def _spent(runs: Sequence[Run | Exception]) -> list[Use]:
    """What those took that gave nothing. Where nobody said it, the price has to say that it is not known."""
    return [one.use for one in runs if isinstance(one, NoRun)]


def _ruled_out(done: Sequence[Run]) -> list[dict[str, str]]:
    """What the model took for a bug and dropped, as it says: nobody has checked it."""
    rows = [row for one in done for row in _list_of(_answer_object(one.answer).get("ruled_out"))[:MOST_RULED_OUT]]
    return [{key: one_line(str(row.get(key) or ""), 300) for key in ("at", "what", "why", "by")} for row in rows]


def _list_of(said: object) -> list[dict[str, Any]]:
    return [row if isinstance(row, dict) else {"what": row} for row in said] if isinstance(said, list) else []


def questions(
    repo: Path, base: str, head: str, model: str, *, says: str = "", cache: Path | None = None, rules_off: Collection[str] = ()
) -> list[str]:
    """What would be asked, letter for letter."""
    known: dict[str, Any] = {}
    with graphs(repo, base, head, cache, lambda report, change: known.update(change=change)) as (report, _):
        read, _sure, leads, asked, _ = _asked(repo, report, known["change"], says, model, [], rules_off)
        return [_question(report.context, text, leads if n == 0 else [], list(read.unread))[0] for n, text in enumerate(asked.texts)]


def _program() -> NoReturn:
    status = 0
    interrupted = False
    try:
        with stop_is_heard():
            try:
                main(None, review, questions, loading=set_aside_to_the_end)
            finally:
                with stop_waits():
                    # A stop can arrive after a worker starts but before its executor records it.
                    for worker in threading.enumerate():
                        if worker is not threading.current_thread() and not worker.daemon:
                            worker.join()
                    close_process_readers()
    except SystemExit as exc:
        if isinstance(exc.code, int) or exc.code is None:
            status = exc.code or 0
        else:
            status = 1
            print(exc.code, file=sys.stderr)
    except BaseException as exc:  # noqa: BLE001 -- report uncaught errors before bypassing Python shutdown
        interrupted = isinstance(exc, KeyboardInterrupt)
        status = 130 if interrupted else 1
        sys.excepthook(type(exc), exc, exc.__traceback__)
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is None:  # the caller may have closed this descriptor before starting Python
                continue
            try:
                stream.flush()
            except OSError:
                status = 120  # Python also reports a nonzero exit when it cannot flush its output.
            except KeyboardInterrupt:
                interrupted = True
                status = 130
        if interrupted:
            # Preserve the signal exit that an uncaught KeyboardInterrupt gives to subprocess callers.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)
        os._exit(status)


if __name__ == "__main__":
    _program()
