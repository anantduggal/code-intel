"""What a function sets before it calls who reads it, and sets after that, or no more, once it is changed (``review/ways/order.py``)."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.ways import Place, order
from code_intel.review.ways.links import Around

APP = """class App:
    def __init__(self):
        self.owner = None
        self.names = []

    def allow(self):
        self.owner = 'ann'

    def check(self):
        return self.owner is not None

    def deep(self):
        return self.check()

    def start(self):
        self.owner = 'ann'
        self.names = ['a']
        self.check()
"""
SETS, CHECKS = "        self.owner = 'ann'\n        self.names", "        self.check()\n"
GO = """package shop

type Guard struct{ Allow bool }

type App struct{ Guard *Guard }

func (a *App) Start(policies []*Policy) {
\ta.Guard.Allow = true
\tfor _, p := range policies {
\t\tp.Provision(a)
\t}
}
"""
POLICY = "package shop\n\ntype Policy struct{}\n\nfunc (p *Policy) Provision(app *App) bool {\n\treturn app.Guard.Allow\n}\n"
GO_AFTER = GO.replace("\ta.Guard.Allow = true\n", "").replace(
    "\t\tp.Provision(a)\n\t}\n", "\t\tp.Provision(a)\n\t}\n\ta.Guard.Allow = true\n"
)

#: The files, the change of the first, the place and what is asked there
ASKED: dict[str, tuple[dict[str, str], str, str, str]] = {
    "set after the call": (
        {"app.py": APP},
        APP.replace(SETS, "        self.names").replace(CHECKS, f"{CHECKS}        self.owner = 'ann'\n"),
        "app.py:10",
        "reads App.owner, which App.start set before it called this and sets after it now: what does it find?",
    ),
    "not set any more": (
        {"app.py": APP},
        APP.replace(SETS, "        self.names"),
        "app.py:10",
        "reads App.owner, which App.start set before it called this and does not set any more: what does it find?",
    ),
    "read one step further": (
        {"app.py": APP.replace(CHECKS, "        self.deep()\n")},
        APP.replace(CHECKS, "        self.deep()\n").replace(SETS, "        self.names"),
        "app.py:10",
        "reads App.owner, which App.start set before it called App.deep and does not set any more: what does it find?",
    ),
    "set by a call that comes later now": (
        {"app.py": APP.replace(SETS, "        self.allow()\n        self.names")},
        APP.replace(SETS, "        self.names").replace(CHECKS, f"{CHECKS}        self.allow()\n"),
        "app.py:10",
        "reads App.owner, which App.start set before it called this and sets after it now: what does it find?",
    ),
    "go, in another file": (
        {"app.go": GO, "policy.go": POLICY, "go.mod": "module shop\n\ngo 1.22\n"},
        GO_AFTER,
        "policy.go:6",
        "reads Guard.Allow, which App.Start set before it called this and sets after it now: what does it find?",
    ),
}


def _places(git_repo, files: dict[str, str], after: str) -> list[Place]:
    repo = git_repo("shop")
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    first = next(iter(files))
    assert files[first] != after
    repo.write(first, after)
    repo.commit("head")
    context = review(repo.path, "HEAD~1..HEAD", checks=()).context
    assert context is not None
    return list(order.places(context, Around(context)))


@pytest.mark.parametrize("case", ASKED)
def test_who_reads_what_is_set_too_late_is_asked(git_repo, case: str) -> None:
    files, after, place, question = ASKED[case]
    (found,) = _places(git_repo, files, after)
    assert (f"{found.path}:{found.lines[0]}", found.question, found.rank) == (place, question, 1)


@pytest.mark.parametrize(
    "after",
    [
        APP.replace("self.names = ['a']", "self.names = ['b']"),
        APP.replace("self.names = ['a']", "self.owner = 'bob'"),
        APP.replace(SETS, "        self.names").replace(CHECKS, f"        self.owner = 'ann'\n{CHECKS}"),
        APP.replace(SETS, "        self.names").replace(CHECKS, ""),
        APP.replace(SETS, "        self.names").replace(
            "        return self.owner is not None", "        self.owner = 'x'\n        return self.owner"
        ),
    ],
    ids=["something else", "set twice before", "only moved, still before", "no call any more", "who reads it sets it first"],
)
def test_what_is_still_set_in_time_is_no_place(git_repo, after: str) -> None:
    assert _places(git_repo, {"app.py": APP}, after) == []
