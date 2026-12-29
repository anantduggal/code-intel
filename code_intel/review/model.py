"""Review findings and the JSON report (schema ``code-intel.review/1``).

A finding is one problem a reviewer would raise, with where to anchor it in the diff and the graph facts behind
it. ``Report.to_dict`` is the stable machine contract that PR integrations consume; see ``REPORT_SCHEMA``.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.review.already_there import Candidate
    from code_intel.review.folder_tools import Head

SCHEMA = "code-intel.review/1"
#: Of the JSON that ``code-intel review`` prints: this report, with the issues before it. In ``/1`` an issue's ``severity`` was its ``proof``.
ISSUES_SCHEMA = "code-intel.review/2"
SEVERITIES = ("error", "warning", "info")
_SEV_RANK = {"error": 3, "warning": 2, "info": 1}

# Rules, in the order a report lists them when severity and confidence tie.
RULES: dict[str, str] = {
    "broken-call": "a call site no longer matches the signature it calls",
    "removed-still-referenced": "a removed or renamed symbol is still referenced",
    "member-became-value": "a field replaced a method or property that code still uses",
    "public-api-break": "a public symbol was removed or changed incompatibly",
    "override-drift": "an override and the method it overrides no longer agree",
    "untested-hub-change": "a widely used symbol changed and code-intel's test selection finds no test for it (a note)",
    "logic-flip": "a condition was inverted in a symbol with callers",
    "undoes-recent-fix": "lines this change rewrites or removes were written by a code fix less than a year ago",
    "field-contract": "a data-model field (dataclass, pydantic, attrs, TypedDict, NamedTuple, Enum) was removed, "
                      "renamed or retyped and code in other files still uses it",
    "required-field": "a data model now requires a field (added without a default, or its default taken away) that "
                      "calls building it do not pass; for a Django model, a NOT NULL column with no default and no "
                      "migration",
    "new-dead-code": "new or changed code that nothing reaches",
    "description-contradiction": "a claim of the description (no behaviour change, non-breaking, docs/tests only, "
                                 "does not change X) that the diff and the graph contradict",
    "description-unclaimed-change": "a change with callers outside the diff, public reach or hub fan-in that the "
                                    "description never names",
    "description-claim-unmet": "a rename or removal the description announces but the diff does not carry out",
    "description-tests": "tests the description claims that the diff does not add, or that do not reach the change",
    "test-regression": "a selected test passes at the base and fails at the head, or a new test fails (--run-tests)",
    "llm": "found by the optional LLM pass (--llm), kept only where the graph can place it",
    "repo-rule-unmet": "the repository's own contributor rules (base side) ask for tests, a changelog entry or "
                       "versionadded / versionchanged, and the change does not do it (--rules)",
    "description-why": "lines this change removes came with a commit that gives a reason and that the description does not name",
    "readds-fixed-code": "lines this change adds were taken out by an earlier code fix, so its bug can come back",
    "async-contract": "a caller still uses the previous await contract",
    "blocking-in-async": "a new synchronous operation can block the event loop",
    "swallowed-exception": "a new call can raise an exception that a broad handler silently consumes",
    "read-then-unconditional-write": "a changed function reads row state and decides on it, then writes the row with no "
                                     "lock and a WHERE / filter that does not re-check that state (a check-then-write "
                                     "race)",
    "design-drift": "a changed function leaves out or drops a practice most of its sibling functions share (a note)",
    "unchecked-none": "a function the change newly calls can return None, and the change uses its result unchecked",
    "framework-rule": "an added line breaks a rule a framework the repository uses documents (rule packs, on only "
                      "for frameworks the repository imports)",
}


@dataclass
class Evidence:
    path: str
    line: int | None
    note: str
    snippet: str = ""
    side: str = "RIGHT"  # RIGHT = head (after), LEFT = base (before)
    fact: str = ""  # the graph fact behind it, e.g. "CALLS edge (import_resolved, conf 1.00)"
    in_diff: bool = False
    column: int | None = None  # character offset, from zero, where the witness has an exact occurrence
    occurrence_line: int | None = None  # where the occurrence starts when it differs from the source statement's line
    member: str = ""  # the member of the finding's symbol when the finding groups several fields


IN_A_REPORT = 20  # places of one finding: more fill what an agent or a page can take, and the title says how many there are


@dataclass
class Finding:
    rule: str
    severity: str
    confidence: float
    title: str
    message: str
    path: str  # anchor: where a reviewer would leave the comment (a changed line when possible)
    line: int | None
    side: str = "RIGHT"
    symbol: str = ""  # graph node id of the symbol the finding is about
    evidence: list[Evidence] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    suggestion: str = ""
    tests: list[str] = field(default_factory=list)  # test ids that reach the symbol (run these)
    tags: list[str] = field(default_factory=list)
    source: str = "graph"  # graph | llm
    more: list[Evidence] = field(default_factory=list)  # the places behind the first :data:`IN_A_REPORT`, for :mod:`code_intel.review.certain`; no report has them
    doubtful: list[str] = field(default_factory=list)  # "path:line" of those that are errors, and yet not certain; the same

    @property
    def id(self) -> str:
        key = f"{self.rule}|{self.symbol or self.path}|{self.title if not self.symbol else ''}"
        return hashlib.sha1(key.encode()).hexdigest()[:12]

    @property
    def places(self) -> list[Evidence]:
        """Every one that was found."""
        return [*self.evidence, *self.more]

    @property
    def score(self) -> float:
        fan_in = float(self.facts.get("callers", 0) or 0)
        return _SEV_RANK.get(self.severity, 0) * 10 + self.confidence * 5 + min(fan_in, 50) / 50

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        del d["more"], d["doubtful"]
        for evidence in d["evidence"]:
            if evidence["column"] is None:
                del evidence["column"]
            if evidence["occurrence_line"] is None:
                del evidence["occurrence_line"]
            if not evidence["member"]:
                del evidence["member"]
        d["id"] = self.id
        d["confidence"] = round(self.confidence, 2)
        return d

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> Finding:
        """The finding that :meth:`to_dict` wrote."""
        own = {key: value for key, value in row.items() if key not in ("id", "evidence")}
        return cls(**own, evidence=[Evidence(**one) for one in row["evidence"]])


@dataclass
class ChangedSymbol:
    id: str
    name: str
    kind: str
    path: str
    line: int | None
    change: str  # added | removed | modified | moved
    callers: int = 0
    caller_files: int = 0
    callers_outside_diff: int = 0
    tests: list[str] = field(default_factory=list)  # the first 5 the test selection finds
    tests_selected: int = 0  # how many it finds
    public: bool = False
    hub: bool = False


#: What the checks and the graph say of a change, by its names in the JSON, there and in the summary.
EXAMINED = ("findings", "changed_symbols", "tests_to_run", "units", "not_in_graph", "facts")
_COUNTED = ("findings", "by_severity", "changed_symbols", "verdict")


@dataclass
class Report:
    base: str
    head: str
    base_sha: str
    head_sha: str
    findings: list[Finding] = field(default_factory=list)
    changed: list[ChangedSymbol] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    tests_to_run: list[str] = field(default_factory=list)
    units: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # why there is no change to review (an empty explicit range)
    not_in_graph: list[str] = field(default_factory=list)  # changed files the graphs lack: reviewed from diff + text
    compared: str = ""  # what was compared, in words, when the review was given no range of commits
    facts: list[Any] = field(default_factory=list)  # review.facts.Fact: what a model review can cite, by id
    is_examined: bool = True  # False: no graph was built, or nobody handed over what the checks say, so it is not known what they would find
    beside: dict[str, Any] | None = field(default=None, repr=False, compare=False)  # what the checks say beside a model (engine.examined): for the JSON alone
    limits: tuple[str, int | None] = ("info", None)  # of the findings that are shown: from which severity on, and how many
    not_seen: list[str] = field(default_factory=list)  # what the checks could not see, or that they did not run, where the text does not show what they found: for the JSON alone
    findings_cut: int = 0  # ranked findings past --max-findings, left out (engine.filter_report)
    context: Any = field(default=None, repr=False, compare=False)  # the checks' Context (graph lookups); not serialized
    tree: Head | None = field(default=None, repr=False, compare=False)  # of changes that are not committed: the files as the model reads them
    change: str = field(default="", repr=False, compare=False)  # the diff that the model was asked about
    repeated_code: list[Candidate] = field(default_factory=list, repr=False, compare=False)

    def ranked(self) -> list[Finding]:
        order = list(RULES)
        return sorted(self.findings, key=lambda f: (-f.score, order.index(f.rule) if f.rule in order else 99, f.path,
                                                    f.line or 0))

    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(SEVERITIES, 0)
        for f in self.findings:
            out[f.severity] = out.get(f.severity, 0) + 1
        return out

    def to_dict(self) -> dict[str, Any]:
        """The JSON. Where it is not known what the checks and the graph would say, it is absent: an empty list says that the checks found nothing."""
        d = self._whole()
        if not self.is_examined:
            for key in EXAMINED:
                del d[key]
            for key in _COUNTED:
                if key != "verdict" or not self.problems:  # that the review is incomplete is known
                    del d["summary"][key]
        return d

    def examined(self) -> dict[str, Any]:
        """What the checks and the graph say of the change (:func:`code_intel.review.engine.examined`)."""
        d = self._whole()
        return {key: d[key] for key in EXAMINED}

    def _whole(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "base": {"ref": self.base, "sha": self.base_sha},
            "head": {"ref": self.head, "sha": self.head_sha},
            "summary": {
                "findings": len(self.findings),
                "by_severity": self.counts(),
                "changed_symbols": len(self.changed),
                "files": len(self.files),
                "verdict": self.verdict(),
                **({"findings_cut": self.findings_cut} if self.findings_cut else {}),  # only when some were left out
            },
            "findings": [f.to_dict() for f in self.ranked()],
            "changed_symbols": [asdict(c) for c in self.changed],
            "files": self.files,
            "tests_to_run": self.tests_to_run,
            "units": self.units,
            "stats": self.stats,
            "notes": [*self.notes, *(note for note in self.not_seen if note not in self.notes)],
            "problems": self.problems,
            "not_in_graph": self.not_in_graph,
            "compared": self.compared,
            "facts": [f.to_dict() for f in self.facts],
        }

    def verdict(self) -> str:
        c = self.counts()
        if self.problems:
            return "incomplete"  # before any finding count: an empty explicit range reviewed nothing
        if c["error"]:
            return "changes-requested"
        if c["warning"]:
            return "needs-attention"
        return "no-blocking-findings"



def unseen_note(line: str) -> str:
    """A changed file the graphs lack (:attr:`Report.not_in_graph`), as code-intel tells a model: no flag or fact there
    means nothing, and the model reads that file from its diff and text."""
    return f"NOT IN CODE-INTEL'S GRAPH (no flag or fact covers these files: read them from their diff and text): {line[:300]}"

REPORT_SCHEMA: dict[str, Any] = {
    "schema": "const 'code-intel.review/1'",
    "base / head": "{ref, sha}; head.sha is 'WORKTREE' for uncommitted changes",
    "summary": "{findings, by_severity{error,warning,info}, changed_symbols, files, verdict}; verdict is "
               "'incomplete' whenever problems[] is not empty. Where there is no graph, as with --quick and --plain, or a check or the "
               "agent's program broke off, it is not known what the checks would find: then only files is here (and verdict, when it is 'incomplete'), and "
               "findings, changed_symbols, tests_to_run, units, not_in_graph and facts are absent, and a note says so",
    "problems[]": "what was not reviewed, and why: an explicit range with no changes (a wrong base or head; no model is "
                  "asked), or the files of a part of a long change that the model gave no answer for; the CLI exits 2",
    "not_in_graph[]": "changed source files the graphs lack (a syntax error the parser drops, syntax newer than its "
                      "grammar, a grammar not installed), one line per side and cause: the review reads them from "
                      "their diff and text alone, with no graph check or context for them; stats.not_in_graph has "
                      "one {path, side, why, deliberate} per file",
    "compared": "what was compared, in words, when no range was given: this branch's work, or a pull request (else empty)",
    "findings[]": (
        "{id (stable across runs: rule+symbol), rule, severity, confidence 0-1, title, message, "
        "path, line, side (RIGHT=head / LEFT=base; the anchor is on a changed line when one exists), symbol, "
        "evidence[{path, line, note, snippet, side, fact, in_diff}], facts{...}, suggestion, tests[], tags[], "
        "source (graph|llm)}; ranked most severe first"
    ),
    "facts[]": "{id (stable: caller:path:line, callee:path:line, test:<test id>, result:path::name, fix:<sha12>, "
               "doc:path:line), kind (caller|callee|test|history|doc), symbol (the changed symbol it is about), path, "
               "line, text (the code there, what the test run showed, or a doc passage's mention line), fact (what "
               "code-intel established), proof (true when code-intel proved it: a call that no longer binds, a test "
               "that passed at the base and fails at the head), passage (doc facts only: the passage as [line, text] "
               "pairs)}: callers and callees to depth 2 and selected tests per changed symbol, plus with "
               "--run-tests the regressions and the changed functions whose result differs on the same input",
    "changed_symbols[]": "{id, name, kind, path, line, change, callers, caller_files, callers_outside_diff, tests (the first 5), tests_selected (how many the selection finds), public, hub}",
    "files[]": "{path, old_path, status, added, removed}",
    "tests_to_run": "test ids (pytest node ids for Python) that code-intel's test selection finds for the changed symbols, closest first; the first 40 (stats.tests_selected counts them all)",
    "units[]": "{id, symbols[], files[], changed_lines}: changed symbols that call each other (one area reviewer each)",
}
