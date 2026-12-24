"""The prompts of a unit review. A pull request is split into its changed units (a function, a method or a
module-level block). A model reviews each unit alone with one general question set, then one call per finding asks
whether that finding is wrong at the commit. Text only: the units are built and the calls run elsewhere. Nothing
here names a kind of bug from one repository.

code-intel's context is in every prompt: each unit's direct callers, callees, tests and linked units, and each
finding's evidence in its verification call. The model never has to ask for it. Leaving it out (:data:`NO_CONTEXT`,
:data:`NO_EVIDENCE`) is a measurement ablation only, never a default: a caller passes ``None`` for every graph part
on purpose. The ablation reads the same text otherwise, so the two arms differ in those blocks alone."""

from __future__ import annotations

from code_intel.review import severity

#: what a review asks of every unit, in the order it reads the code: the unit's own logic, then what crosses its edge
#: (callers, errors), then what it shares (state, concurrency), then what should have changed along with it
UNIT_QUESTIONS: tuple[tuple[str, str], ...] = (
    (
        "logic",
        "Logic: does the new code do what its name, its docstring and the description say, for every input it can "
        "get (empty, zero, None, one item, the edge of a range or loop, a value of another type)? Check each changed "
        "condition and each changed computation.",
    ),
    (
        "callers",
        "Callers: does a caller rely on something this change alters: the return value, its type or None, an "
        "exception raised or no longer raised, an argument's meaning, order or default, a side effect? Read each "
        "caller's line, and name the one that breaks.",
    ),
    (
        "errors",
        "Error paths: when a step here fails (an exception, a None or missing value, an empty result, a timeout), "
        "does the new code still release what it holds, report the failure and return what its callers handle? Is "
        "an error now swallowed, or raised where no caller catches it?",
    ),
    (
        "state",
        "State and data: does every write that needs a matching update still get it? Are counts, caches and indexes "
        "kept in step? Is nothing left half done when a step fails, and does no reader see a stale or partial value?",
    ),
    (
        "concurrency",
        "Concurrency: if this runs more than once at the same time (threads, async tasks, requests, retries), can two "
        "runs interleave badly: a check and then an act on shared state, an await between a read and its write, a "
        "missing await, a blocking call inside async code, a lock not held, work done twice or lost?",
    ),
    (
        "left_behind",
        "Left behind: does the change miss something that should change with it: another branch, overload or copy "
        "of the same logic, a caller or a test still on the old behaviour, a constant, setting, schema or message "
        "that now disagrees?",
    ),
)

#: the context block code-intel's graph gives a unit: direct neighbours only. An empty part reads "none found", which
#: is a fact about the code (code-intel found none), unlike the arm that is given no context
CONTEXT = """What code-intel shows around this unit (direct neighbours only):
Callers, each by its calling line:
{callers}
Callees, each by its line:
{callees}
Tests that reach it:
{tests}
Other units of this change that it calls or that call it:
{linked}"""

NONE_FOUND = "none found"

#: what breaking a contract shown means: the same for the repository's functions and for installed packages
_CONTRACT_RULE = (
    "A call that breaks a contract shown is a bug in this change: an argument the function does not take, a None it can "
    "return used as a value, or an error it raises for an input this change now passes, left uncaught."
)

#: The parts that follow code-intel's context, each behind its builder's switch: (keyword, title, the one rule that
#: says what in it is a bug). A part is shown only when it holds rows: None (its switch off) or "" (looked for, none
#: found) shows nothing, so a switch that is off leaves the prompt byte for byte as it was. Each row starts with the
#: path:line it quotes, as code-intel writes it.
EXTRA_PARTS: tuple[tuple[str, str, str], ...] = (
    (
        "callee_contracts",
        "The contracts of the repository's functions this unit calls, as their code states them (signature, docstring, "
        "where they raise or return None):",
        _CONTRACT_RULE,
    ),
    (
        "contracts",
        "The contracts of the installed package functions this unit calls, as their source states them (signature, "
        "docstring, what they raise, whether they can return None, deprecation):",
        _CONTRACT_RULE + " A deprecation alone is not a bug.",
    ),
    (
        "fields",
        "Other places in the repository that read, write or declare the names this unit reads or writes:",
        "A write that breaks what another reader of the same name expects, or a reader or writer this change should "
        "have updated with it, is a bug.",
    ),
    (
        "siblings",
        "How other code calls what this unit calls, and uses the result:",
        "Where this unit calls or uses a result differently (an argument they pass, a result they check), report it only "
        "when the code shown shows how it fails.",
    ),
)

NO_CONTEXT = "Nothing outside this unit is shown: judge from the change, the unit's body and the description."

#: what code-intel shows for one finding in its verification call: the caller, callee and test lines and the flags
#: the finding cites, so the verdict rests on the same code the finding does
EVIDENCE = """What code-intel shows for this finding (the lines and flags it cites):
{evidence}"""

NO_EVIDENCE = "Nothing from code-intel is shown for this finding: judge from the code below."

#: the base body's place when the unit has none: a unit new in this change, or a block whose old text is only in
#: the change's removed lines
NO_BASE_BODY = "(not shown: the unit is new, or its old lines are only the change's removed lines)"

#: The description's part never holds one: the author's words are for the step after the search (:mod:`code_intel.review.accepted`).
UNIT_PROMPT = """You review ONE unit of a pull request: {unit}. Decide whether this change introduces a bug in this \
unit, or through it in code that uses it.

The pull request's description:
(none given)

The change to this unit (its hunks, head line numbers):
{diff}

The unit's whole new body (head line numbers):
{body}

{context}

Answer each question for this unit, from the code shown:
{questions}

Most units have no bug: "no bug" with no issues is the expected answer unless the code shown shows a failure. Report \
a bug only when the code shown shows how it happens: the trigger (an input, a caller or a state), the wrong result, \
and the head line where it happens; for a caller, state or concurrency bug also the line where it breaks. A doubt the \
code shown cannot settle is not a bug. A question that does not apply gets "does not apply". Style, naming, comments, \
type hints, logging, missing tests, and "consider adding validation" without a concrete failing input are not bugs. \
One defect per issue.

Answer with one JSON object and nothing else, "answers" first:
{schema}
Confidence: 9-10 = you traced it in the code shown, with a concrete trigger; 7-8 = it needs one reasonable \
assumption about code not shown; 5-6 = plausible but unverified; below 5 = a suspicion. {severity_ask} "verdict" is "bug" exactly \
when "issues" is not empty. Copy each evidence line from the code shown, with its path and line."""

_ISSUE = (
    '{{"path": "<file>", "line": <head line>, "symbol": "<function or class>", "what": "<ONE sentence: the trigger '
    '(input, caller or interleaving), then the wrong result>", ' + severity.KEY + '"confidence": <0-10>, "evidence": [{{"kind": '
    '"caller|callee|test|diff", "path": "<file>", "line": <line>, "text": "<the line, copied>"}}], "fix": "<one '
    'sentence if you know it, else empty>"}}'
)

VERIFY_PROMPT = """You check one finding a reviewer reported about a pull request, against the code at the pull \
request's head.

The finding:
{finding}

The code around it (head line numbers):
{code}

{evidence}

The whole body of the unit it is in, at the head:
{body}

The same unit before the change (base line numbers):
{base_body}

The change:
{diff}

Is this finding wrong at this commit? It is wrong when the code shown makes the failure impossible (a guard, a \
check, a type, a default, an earlier return) or does not do what the finding says it does. Read the lines the \
finding names before you answer.
- "yes": it is wrong. Quote the one line of the head's code, exactly as shown, that proves it.
- "no": the head's code lets the failure happen. Quote the line where it happens.
- "unsure": the code shown settles neither, and "proof" is empty.

Then: does the same failure happen before this change? Read the unit before the change and the change's removed \
lines (their base line numbers are marked "b"), and answer "at_base":
- "yes": the old code fails the same way, so this change did not introduce it;
- "no": the old code did not fail this way;
- "unsure": the change shown cannot tell.

Answer with one JSON object and nothing else:
{{"wrong_at_this_commit": "yes" | "no" | "unsure", "proof": "<one line copied from the code shown, or empty>", \
"at_base": "yes" | "no" | "unsure"}}"""


def _schema() -> str:
    answers = ", ".join(f'"{key}": "<one line: what you checked, and what you found>"' for key, _ in UNIT_QUESTIONS)
    return '{"answers": {' + answers + '}, "verdict": "bug" | "no bug", "issues": [' + _ISSUE.format() + "]}"


def unit_prompt(
    *,
    unit: str,
    diff: str,
    body: str,
    callers: str | None,
    callees: str | None,
    tests: str | None,
    linked: str | None,
    callee_contracts: str | None = None,
    contracts: str | None = None,
    fields: str | None = None,
    siblings: str | None = None,
) -> str:
    """The prompt for one unit. Each graph part is one line per item, as code-intel lists them; an empty one reads
    :data:`NONE_FOUND`. Required, so no caller leaves the context out by omission: every part None is the ablation
    without the graph (:data:`NO_CONTEXT`). The parts of :data:`EXTRA_PARTS` follow the context, each only when it
    holds rows; None or "" leaves the prompt as it is without it. They are optional while their builders are behind
    a switch; once one is on by default, it becomes required like the graph parts."""
    parts = {"callers": callers, "callees": callees, "tests": tests, "linked": linked}
    shown = any(v is not None for v in parts.values())
    context = CONTEXT.format(**{k: (v or "").strip() or NONE_FOUND for k, v in parts.items()}) if shown else NO_CONTEXT
    extra = {"callee_contracts": callee_contracts, "contracts": contracts, "fields": fields, "siblings": siblings}
    shown_rows = [(title, rows.strip(), rule) for key, title, rule in EXTRA_PARTS if (rows := extra[key] or "").strip()]
    context = "\n\n".join([context, *(f"{title}\n{rows}\n{rule}" for title, rows, rule in shown_rows)])
    questions = "\n".join(f"{n}. {text}" for n, (_, text) in enumerate(UNIT_QUESTIONS, 1))
    return UNIT_PROMPT.format(
        unit=unit,
        diff=diff,
        body=body,
        context=context,
        questions=questions,
        schema=_schema(),
        severity_ask=severity.ask(),
    )


def verify_prompt(*, finding: str, code: str, body: str, base_body: str, diff: str, evidence: str | None) -> str:
    """The prompt that asks whether one finding is wrong at the commit, and whether the same failure was there before
    the change. It shows code-intel's evidence for the finding: the lines and flags it cites, one per line (an empty
    one reads :data:`NONE_FOUND`; None is the ablation without the graph, :data:`NO_EVIDENCE`). It also shows the
    unit's whole base body (empty for a new unit: :data:`NO_BASE_BODY`), so the base is judged on the code as it was,
    not on the removed lines alone. Both arms get the base body: it is the change's own code, not code-intel's."""
    shown = NO_EVIDENCE if evidence is None else EVIDENCE.format(evidence=evidence.strip() or NONE_FOUND)
    base = base_body.rstrip() or NO_BASE_BODY
    return VERIFY_PROMPT.format(finding=finding, code=code, evidence=shown, body=body, base_body=base, diff=diff)
