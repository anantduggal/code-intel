"""Public, two-commit examples of async contracts in the default graph review."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.model import Finding, Report
from code_intel.review.pack import pack_context
from pipeline.checker import native_program

_SYNC = "def price():\n    return 12\n"
_ASYNC = "async " + _SYNC
_IMPORT = "from shop.catalog import price\n"


def _review(git_repo, before: str, after: str, client: str, *, old_client: str | None = None):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/catalog.py", before)
    repo.write("shop/cart.py", old_client if old_client is not None else client)
    repo.commit("before")
    repo.write("shop/catalog.py", after)
    repo.write("shop/cart.py", client)
    repo.commit("after")
    return review(repo.path, "HEAD~1..HEAD")


def _side_by_side(git_repo, cases: dict[str, tuple[str, str, str]]) -> dict[str, list[Finding]]:
    """One review of all *cases* (the module before, after, and its user), each in a package of its own: what each is told."""
    repo = git_repo("shops")
    folders = {name: f"shop_{n}" for n, name in enumerate(cases)}
    for side, message in enumerate(("before", "after")):
        for name, (*modules, client) in cases.items():
            repo.write(f"{folders[name]}/__init__.py", "")
            repo.write(f"{folders[name]}/catalog.py", modules[side])
            repo.write(f"{folders[name]}/cart.py", client.replace("from shop.", f"from {folders[name]}."))
        repo.commit(message)
    found = _async_findings(review(repo.path, "HEAD~1..HEAD"))
    told = {name: [f for f in found if f.path.startswith(f"{folder}/")] for name, folder in folders.items()}
    assert sum(map(len, told.values())) == len(found)  # none stands outside of the cases
    return told


def _async_findings(report):
    return [f for f in report.findings if f.rule in {"async-contract", "blocking-in-async"}]


def test_async_change_cites_sync_and_async_users_outside_the_diff(git_repo):
    client = _IMPORT + "\ndef total():\n    return price() + 1\n\nasync def update():\n    price()\n"
    report = _review(git_repo, _SYNC, _ASYNC, client)
    [finding] = _async_findings(report)
    assert finding.rule == "async-contract"
    assert (finding.path, finding.line) == ("shop/catalog.py", 1)
    assert finding.facts["sites_outside_diff"] == 2
    assert [(s.path, s.line, s.in_diff) for s in finding.evidence] == [("shop/cart.py", 4, False), ("shop/cart.py", 7, False)]
    assert finding.evidence[0].snippet == "return price() + 1"
    assert finding.evidence[1].note.startswith("async caller")
    assert "shop/cart.py:4" in finding.title
    assert finding.title in pack_context(report, report.context)


@pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")
def test_a_call_that_the_type_checker_linked_is_read_too(git_repo, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    before = _SYNC + "class Catalog:\n    def price(self):\n        return 12\nclass Fixed:\n    def price(self):\n        return 1\n"
    after = _ASYNC + before.removeprefix(_SYNC).replace("def price", "async def price", 1)
    clients = {
        _IMPORT + "def total():\n    return price() + 1\n": [3],
        "from shop.catalog import Catalog\ndef total(c: Catalog):\n    return c.price() + 1\n": [3],
        "from shop.catalog import Catalog, Fixed\ndef total(c: Catalog | Fixed):\n    return c.price() + 1\n": [],  # one of two
    }
    found = _side_by_side(git_repo, {client: (before, after, client) for client in clients})
    assert {client: [e.line for f in told for e in f.evidence] for client, told in found.items()} == clients


def test_sync_change_flags_only_the_awaited_call(git_repo):
    client = _IMPORT + "async def total():\n    return await price()\ndef now():\n    return price()\n"
    [finding] = _async_findings(_review(git_repo, _ASYNC, _SYNC, client))
    assert finding.rule == "async-contract"
    assert "TypeError" in finding.message
    assert [e.line for e in finding.evidence] == [3]


def test_import_alias_and_multiline_call(git_repo):
    client = "from shop.catalog import price as quote\nasync def total():\n    value = quote(\n    )\n    return value + 1\n"
    [finding] = _async_findings(_review(git_repo, _SYNC, _ASYNC, client))
    assert finding.evidence[0].snippet == "value = quote("


def test_awaiting_attribute_result_does_not_await_the_receiver(git_repo):
    client = _IMPORT + "async def total():\n    return await price().convert()\n"
    [finding] = _async_findings(_review(git_repo, _SYNC, _ASYNC, client))
    assert finding.rule == "async-contract"


def test_method_change_tracks_the_resolved_receiver(git_repo):
    before = "class Catalog:\n    def price(self):\n        return 12\n"
    client = "from shop.catalog import Catalog\ndef total():\n    catalog = Catalog()\n    return catalog.price() + 1\n"
    [finding] = _async_findings(_review(git_repo, before, before.replace("def price", "async def price"), client))
    assert finding.evidence[0].line == 4


#: What a user may do with a coroutine: nothing is wrong with any of it.
CONSUMED = [
    "return await price()",
    "return await asyncio.gather(price())",
    "asyncio.create_task(price())",
    "pending = price()\n    return await pending",
    "pending = price()\n    asyncio.create_task(pending)",
    "return await (\n        price()\n    )",
    "await asyncio.to_thread(lambda: asyncio.run(price()))",
]
#: The module before and after, and its user.
OTHER_CONTRACTS = [
    (_SYNC, _ASYNC, "def total() -> Awaitable[int]:\n    return price()"),
    (_SYNC, _ASYNC, "def total():\n    return asyncio.run(price())"),
    (_ASYNC, "def price() -> Awaitable[int]:\n    return pending()\n", "async def total():\n    return await price()"),
    (_ASYNC, "def price():\n    return pending()\n", "async def total():\n    return await price()"),
    (_SYNC, _SYNC.replace("12", "13"), "def total():\n    return price()"),
    (_SYNC, "async def price():\n    yield 1\n", "async def total():\n    async for x in price():\n        print(x)"),
    (_SYNC, "@wrapper\n" + _ASYNC, "def total():\n    return price()"),
    (_SYNC, _ASYNC, "def total(price):\n    return price()"),
]


_MORE = "def more():\n    return total()\n"
_AGAIN = "def again(n):\n    return again(n - 1) if n else total()\n"


@pytest.mark.parametrize("gives", ["return price()", "found = price()\n    return found"])
@pytest.mark.parametrize(
    ("between", "use", "fails"),
    [
        ("", "await total()", False),
        ("", "total()", True),
        (_MORE, "await more()", False),
        (_MORE, "print(1 + more())", True),
        (_AGAIN, "await again(1)", False),
    ],
)
def test_who_hands_the_coroutine_on_breaks_nothing_himself(git_repo, gives, between, use, fails):
    """``total`` gives its caller what ``price`` gives. The use that fails is the one that does not await it, however far up."""
    client = _IMPORT + f"def total():\n    {gives}\n{between}async def now():\n    {use}\n"
    found = [(e.path, e.line) for f in _async_findings(_review(git_repo, _SYNC, _ASYNC, client)) for e in f.evidence]
    assert found == [("shop/cart.py", len(client.splitlines()))] * fails


@pytest.mark.parametrize(
    "users",
    [
        "def now(run):\n    return run(total)\n",
        "due = lambda: total() + 1\n",
        "",
    ],
    ids=["a value", "a lambda", "nobody"],
)
def test_who_hands_it_on_is_named_where_not_all_his_users_can_be_read(git_repo, users):
    client = _IMPORT + "def total():\n    return price()\n" + users
    [finding] = _async_findings(_review(git_repo, _SYNC, _ASYNC, client))
    assert [e.snippet for e in finding.evidence] == ["return price()"]


@pytest.mark.parametrize("name", ["price", "total"], ids=["itself", "handed on"])
@pytest.mark.parametrize(
    ("use", "fails"),
    [("due = {}() + 1\n", True), ("if __name__ == '__main__':\n    print(1 + {}())\n", True), ("asyncio.run({}())\n", False)],
)
def test_the_code_of_a_module_is_a_user_too(git_repo, name, use, fails):
    client = "import asyncio\n" + _IMPORT + "def total():\n    return price()\nasync def now():\n    await total()\n" + use.format(name)
    found = [e.line for f in _async_findings(_review(git_repo, _SYNC, _ASYNC, client)) for e in f.evidence]
    assert found == [len(client.splitlines())] * fails


@pytest.mark.parametrize("head", ["@route\ndef total():", "def total() -> int:"], ids=["a decorator", "a declared result"])
def test_a_function_that_says_what_it_gives_is_named_itself(git_repo, head):
    """What a decorator does with the coroutine is not known, and a declared ``int`` is none."""
    client = _IMPORT + f"from shop.web import route\n{head}\n    return price()\nasync def now():\n    await total()\n"
    [finding] = _async_findings(_review(git_repo, _SYNC, _ASYNC, client))
    assert [e.snippet for e in finding.evidence] == ["return price()"]


def test_consumed_coroutines_and_other_contracts_are_silent(git_repo):
    client = _IMPORT + "import asyncio\nfrom typing import Awaitable\n"
    cases = {use: (_SYNC, _ASYNC, f"{client}async def total():\n    {use}\n") for use in CONSUMED}
    cases |= {f"{after}{use}": (before, after, f"{client}{use}\n") for before, after, use in OTHER_CONTRACTS}
    told = "async def total():\n    price()"
    found = _side_by_side(git_repo, cases | {told: (_SYNC, _ASYNC, f"{client}{told}\n")})
    assert [case for case, findings in found.items() if findings] == [told]


#: What a new line of a helper imports, does, and is told as.
BLOCKS = [
    ("from time import sleep as pause", "pause(1)", "time.sleep"),
    ("import requests as http", "http.get(url)", "requests.get"),
    ("import httpx as http", "http.post(url)", "httpx.post"),
    ("from urllib.request import urlopen", "urlopen(url)", "urllib.request.urlopen"),
    ("import subprocess", "subprocess.run(args)", "subprocess.run"),
    ("from pathlib import Path", "Path('data').read_text()", "pathlib.Path().read_text"),
    ("", "open('data').read()", "builtins.open"),
]
SLEEPS = "import time\ndef price():\n    time.sleep(1)\n"
#: The module before and after, and its user: nothing new holds up a loop.
NO_NEW_BLOCK = [
    (_SYNC, SLEEPS, "def total():\n    price()"),
    (_SYNC, SLEEPS, "async def total():\n    await asyncio.to_thread(price)"),
    (_ASYNC, "import time\nasync def price():\n    await asyncio.to_thread(time.sleep, 1)\n", ""),
    (_ASYNC, "import time\nasync def price():\n    await asyncio.to_thread(lambda: time.sleep(1))\n", ""),
    (_ASYNC, "import asyncio\nasync def price():\n    await asyncio.sleep(1)\n", ""),
    (_ASYNC, "import requests\nasync def price():\n    from . import requests\n    return requests.get('k')\n", ""),
    (_ASYNC, "import requests\nasync def price(requests):\n    return requests.get('k')\n", ""),
    (_ASYNC, "async def price():\n    def inner():\n        open('data')\n    return inner\n", ""),
    ("import time\nasync def price():\n    time.sleep(1)\n", "import time\nasync def price():\n    time.sleep(2)\n", ""),
]


def test_new_io_in_a_sync_helper_cites_its_unchanged_async_caller_and_nothing_else_is_told(git_repo):
    waits = _IMPORT + "async def total():\n    return price()\n"
    cases = {name: (_SYNC, f"{imports}\ndef price():\n    return {does}\n", waits) for imports, does, name in BLOCKS}
    silent = {f"{after}{use}": (before, after, f"{_IMPORT}import asyncio\n{use}\n") for before, after, use in NO_NEW_BLOCK}
    found = _side_by_side(git_repo, cases | silent)
    assert [case for case in silent if found[case]] == []
    for name in cases:
        [finding] = found[name]
        assert (finding.rule, finding.path.partition("/")[2], finding.line) == ("blocking-in-async", "catalog.py", 3), name
        assert name in finding.title
        assert [(e.path.partition("/")[2], e.line) for e in finding.evidence] == [("catalog.py", 3), ("cart.py", 3)], name


def test_new_call_to_existing_blocking_helper(git_repo):
    helper = "import time\ndef price():\n    time.sleep(1)\n    return 12\n"
    before = _IMPORT + "async def total():\n    return 12\n"
    [finding] = _async_findings(_review(git_repo, helper, helper, before.replace("12", "price()"), old_client=before))
    assert finding.path == "shop/cart.py" and finding.line == 3
    assert finding.evidence[0].path == "shop/catalog.py"


def test_direct_blocking_operation_in_async_code(git_repo):
    after = "import time\nasync def price():\n    time.sleep(1)\n    return 12\n"
    [finding] = _async_findings(_review(git_repo, _ASYNC, after, ""))
    assert finding.rule == "blocking-in-async" and finding.line == 3


def test_blocking_path_through_sync_wrappers_cites_each_call_once(git_repo):
    client = (
        _IMPORT
        + """
def subtotal():
    return price()

async def total():
    return subtotal()
"""
    )
    after = "import time\ndef price():\n    time.sleep(1)\n    return 12\n"
    [finding] = _async_findings(_review(git_repo, _SYNC, after, client))
    assert finding.rule == "blocking-in-async"
    assert [(e.path, e.line) for e in finding.evidence] == [("shop/catalog.py", 3), ("shop/cart.py", 7), ("shop/cart.py", 4)]
    assert [e.snippet for e in finding.evidence] == ["time.sleep(1)", "return subtotal()", "return price()"]
    assert "shop/catalog.py:3" in finding.title and "shop/cart.py:7" in finding.title


def test_worker_decorator_stops_the_blocking_path(git_repo):
    client = _IMPORT + "async def total():\n    return await price()\n"
    before = "from asgiref.sync import sync_to_async\n@sync_to_async\n" + _SYNC
    after = "import time\n" + before.replace("return 12", "time.sleep(1)\n    return 12")
    assert not _async_findings(_review(git_repo, before, after, client))


def test_sync_call_cycle_without_an_async_entry_is_silent(git_repo):
    before = "def price():\n    return total()\ndef total():\n    return price()\n"
    after = "import time\n" + before.replace("return total()", "time.sleep(1)\n    return total()")
    assert not _async_findings(_review(git_repo, before, after, ""))


def test_an_async_conversion_exposes_existing_io(git_repo):
    before = "import time\ndef price():\n    time.sleep(1)\n    return 12\n"
    [finding] = _async_findings(_review(git_repo, before, before.replace("def price", "async def price"), ""))
    assert finding.rule == "blocking-in-async" and finding.line == 2
    assert finding.evidence[0].line == 3 and not finding.evidence[0].in_diff


@pytest.mark.parametrize(
    "provider",
    [
        "requests/__init__.py",
        "src/requests/__init__.py",
        "requests.py",
        "src/requests.py",
        "packages/service/src/requests.py",
        "packages/service/src/requests/client.py",
    ],
)
def test_library_provider_does_not_inherit_its_own_consumer_rules(git_repo, provider):
    repo = git_repo("provider")
    repo.write(provider, "def get(key):\n    return key\n")
    repo.write("worker.py", _ASYNC)
    repo.commit("base")
    repo.write("worker.py", "import requests as local\nasync def price():\n    return local.get('value')\n")
    repo.commit("use local implementation")
    assert not _async_findings(review(repo.path, "HEAD~1..HEAD"))


def test_established_rules_win_ties_with_async_warnings():
    report = Report("base", "head", "", "")
    rules = ["blocking-in-async", "async-contract", "broken-call"]
    report.findings = [Finding(rule, "warning", 0.9, rule, "", "worker.py", 1) for rule in rules]
    assert [f.rule for f in report.ranked()] == ["broken-call", "async-contract", "blocking-in-async"]
