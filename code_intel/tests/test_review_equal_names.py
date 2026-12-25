"""A name that a module sets itself is no function of that name in another file, and no check may say that its use fails.

The graph links a bare call to the only definition of its name when nothing else says what it is (``global_fuzzy``). That is a guess: a
finding that says "this line fails" needs a link that the code makes."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

ROUTER = "def resolve(name, config):\n    return config[name]\n"
#: ``resolve`` is what ``hooks()`` gives, as a package does that loads its names on first use (PEP 562).
LAZY = "def hooks(names):\n    def find(name):\n        return names[name]\n\n    return list(names), find\n"
SETS = "from shop.lazy import hooks\n\nnames, resolve = hooks({'a': 1})\n\n\n"


@pytest.fixture
def told(git_repo):
    """What the review says of a change of one file, beside a file that uses its own ``resolve``."""

    def of(uses: str, path: str, new: str, before: str = "") -> set[tuple[str, str]]:
        repo = git_repo("shop")
        repo.write("shop/__init__.py", "")
        repo.write("shop/lazy.py", LAZY)
        repo.write("shop/router.py", ROUTER)
        repo.write("shop/api.py", SETS + (before or uses))
        repo.commit("start")
        repo.write(path, new)
        repo.commit("change")
        found = review(repo.path, "HEAD~1..HEAD").findings
        return {(f.rule, e.path) for f in found if f.severity in ("error", "warning") for e in f.evidence if e.path == "shop/api.py"}

    return of


GIVES = "def get(name):\n    return resolve(name)\n"
READS = "def get(name):\n    return resolve(name).title()\n"
AWAITS = "async def get(name):\n    return await resolve(name)\n"


def test_a_call_of_a_name_the_module_sets_is_not_held_against_a_like_named_function(told) -> None:
    assert not told(GIVES, "shop/api.py", SETS + GIVES, before="def get(name):\n    return name\n")


@pytest.mark.parametrize(
    ("uses", "router"),
    [
        (GIVES, "def resolve(name, config, adapters):\n    return config[name]\n"),
        (READS, "def resolve(name, config):\n    if name in config:\n        return config[name]\n    return None\n"),
        (READS, "async def resolve(name, config):\n    return config[name]\n"),
        (GIVES, "def find(name, config):\n    return config[name]\n"),
        (GIVES, "LIMIT = 1\n"),
        (AWAITS, "import time\n\n\ndef resolve(name, config):\n    time.sleep(1)\n    return config[name]\n"),
    ],
    ids=["another argument", "gives None", "async", "renamed", "removed", "blocks"],
)
def test_a_change_of_a_like_named_function_breaks_nobody_who_has_a_name_of_his_own(told, uses, router) -> None:
    assert not told(uses, "shop/router.py", router)
