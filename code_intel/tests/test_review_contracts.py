"""Inbound contracts (code_intel/review/contracts.py): a change that starts calling a function gets that function's
contract in the review context, read from the callee's own code; callees it already called on lines it did not touch,
and callees with nothing notable, stay out of it.
"""

from __future__ import annotations

from code_intel.review.contracts import contract_lines
from code_intel.review.engine import review
from code_intel.review.pack import pack_context

PYPROJECT = '[project]\nname = "shop"\nversion = "0"\n'

DB = '''import warnings


def find_user(session, user_id):
    """Look a user up. Must be called inside an open transaction."""
    row = session.get(user_id)
    if row is None:
        return None
    return row


def old_total(items):
    warnings.warn("use cart_total()", DeprecationWarning)
    return sum(items)


def save(session, user):
    session.add(user)
    session.commit()


def parse_amount(text: str) -> int:
    # FIXME: a negative amount is read as positive
    try:
        return abs(int(text))
    except Exception:
        pass
    return None


async def fetch_rate(code):
    if not code:
        raise ValueError("no currency code")
    return 1.0


def plain(x):
    return x + 1
'''

API_BASE = """from shop.db import find_user, plain


def handler(session, user_id):
    user = find_user(session, user_id)
    return plain(user_id), user
"""

API_HEAD = """from shop.db import fetch_rate, find_user, old_total, parse_amount, plain, save


def handler(session, user_id):
    user = find_user(session, user_id)
    total = old_total([1, 2]) + parse_amount("3")
    save(session, user)
    return plain(user_id), user, total


async def convert(code):
    return await fetch_rate(code)
"""


def _repo(git_repo):
    repo = git_repo("contracts")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/db.py", DB)
    repo.write("shop/api.py", API_BASE)
    repo.commit("base")
    repo.write("shop/api.py", API_HEAD)
    repo.commit("the handler starts saving and totals; a converter")
    return repo


def _lines(report, qual: str) -> list[str]:
    sid = next(c.id for c in report.changed if c.id.endswith(f":{qual}:Function"))
    return contract_lines(report.context, sid)


def test_each_new_callee_brings_its_contract_from_its_own_code(git_repo):
    report = review(_repo(git_repo).path, "HEAD~1..HEAD")
    text = "\n".join(_lines(report, "handler"))
    # the four functions handler starts calling, each with what its own code says
    assert "returns None at line" in text.split("`parse_amount`")[1]
    assert "deprecated (warns DeprecationWarning at line 13)" in text
    assert "side effect: commits a transaction (line 19)" in text
    assert "needs the caller's DB session or connection (`session`)" in text
    assert "known weak: FIXME at line 23: a negative amount is read as positive" in text
    assert "known weak: swallows exceptions at line 26" in text
    assert "known weak: annotated `-> int` but returns None at line 28" in text
    # find_user is called as before, on a line the change did not touch: not newly relied on, so not listed;
    # plain is called again on a changed line but promises nothing notable
    assert "`find_user`" not in text and "`plain`" not in text


def test_an_async_callee_the_change_awaits_names_what_it_raises(git_repo):
    report = review(_repo(git_repo).path, "HEAD~1..HEAD")
    text = "\n".join(_lines(report, "convert"))
    assert "`fetch_rate`" in text and "raises ValueError" in text
    # convert already awaits it, so the await is no longer a need at this call
    assert "needs to be awaited" not in text


JOBS = """import asyncio

from shop.db import fetch_rate


async def awaited(code):
    return await fetch_rate(code)


async def scheduled(code):
    return await asyncio.gather(fetch_rate(code))


def forgotten(code):
    return fetch_rate(code)
"""


def test_an_await_is_a_need_only_where_the_call_lacks_one(git_repo):
    repo = git_repo("awaits")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/db.py", DB)
    repo.write("shop/jobs.py", "")
    repo.commit("base")
    repo.write("shop/jobs.py", JOBS)
    repo.commit("jobs")
    report = review(repo.path, "HEAD~1..HEAD")
    need = "needs to be awaited in a running event loop (async def)"
    # awaited, or handed on to code that schedules it: satisfied; a bare call: the coroutine never runs
    assert need not in "\n".join(_lines(report, "awaited"))
    assert need not in "\n".join(_lines(report, "scheduled"))
    assert need in "\n".join(_lines(report, "forgotten"))


def test_the_review_context_carries_the_contracts(git_repo):
    report = review(_repo(git_repo).path, "HEAD~1..HEAD")
    context = pack_context(report, report.context)
    assert "callees it newly relies on (their contracts):" in context
    assert "`old_total`" in context


def test_a_change_that_calls_nothing_new_gets_no_contract_section(git_repo):
    repo = git_repo("quiet")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/db.py", DB)
    repo.write("shop/api.py", API_BASE)
    repo.commit("base")
    repo.write("shop/api.py", API_BASE.replace("return plain(user_id), user", "result = plain(user_id), user\n    return result"))
    repo.commit("a local rewrite")
    report = review(repo.path, "HEAD~1..HEAD")
    # find_user's call line is untouched; plain's line changed but plain promises nothing notable
    assert _lines(report, "handler") == []
    assert "callees it newly relies on" not in pack_context(report, report.context)


USERS_HEAD = """from shop.db import find_user, plain

GUEST = object()


def greet(session, uid):
    user = find_user(session, uid)
    return "hello " + user.name


def email_of(session, uid):
    return find_user(session, uid).email


def guarded(session, uid):
    user = find_user(session, uid)
    if user is None:
        return ""
    return user.name


def defaulted(session, uid):
    user = find_user(session, uid) or GUEST
    return user.name


def counted(n):
    total = plain(n)
    return total.real
"""


def test_a_result_that_may_be_none_used_unchecked_is_a_finding(git_repo):
    repo = git_repo("none")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/db.py", DB)
    repo.write("shop/users.py", "")
    repo.commit("base")
    repo.write("shop/users.py", USERS_HEAD)
    repo.commit("greetings")
    findings = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "unchecked-none"]
    by_symbol = {f.symbol.split(":")[1]: f for f in findings}
    # greet reads user.name on the line after the call; email_of uses the call's result directly
    assert set(by_symbol) == {"greet", "email_of"}
    assert by_symbol["greet"].line == 8 and "`user` is used unchecked at line 8" in by_symbol["greet"].title
    assert by_symbol["email_of"].line == 12
    # the evidence points at the callee's own `return None`
    assert by_symbol["greet"].evidence[0].path == "shop/db.py" and by_symbol["greet"].evidence[0].line == 8
    # silent: a None check first (guarded), a default (defaulted), a callee that never returns None (counted)


def test_an_unchecked_use_on_a_line_the_change_did_not_add_is_not_this_changes_finding(git_repo):
    repo = git_repo("old-use")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("shop/__init__.py", "")
    repo.write("shop/db.py", DB)
    repo.write(
        "shop/users.py",
        "from shop.db import find_user\n\n\ndef greet(session, uid):\n    user = find_user(session, uid)\n    return user.name\n",
    )
    repo.commit("base")
    repo.write(
        "shop/users.py",
        "from shop.db import find_user\n\n\ndef greet(session, uid):\n    user = find_user(session, uid)\n    return user.name\n\n\nVERSION = 2\n",
    )
    repo.commit("a constant")
    assert [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "unchecked-none"] == []


def test_the_section_is_capped_with_the_most_notable_callees_first(git_repo):
    helpers = "".join(f"def raises_{i}():\n    raise ValueError({i})\n\n\n" for i in range(5))
    helpers += "def weak():\n    # FIXME: wrong for empty input\n    return 1\n\n\n"
    helpers += "def maybe(x):\n    if x:\n        return x\n    return None\n"
    calls = "".join(f"    raises_{i}()\n" for i in range(5)) + "    weak()\n    maybe(1)\n"
    repo = git_repo("cap")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("app/__init__.py", "")
    repo.write("app/helpers.py", helpers)
    repo.write("app/main.py", "def run():\n    return 0\n")
    repo.commit("base")
    names = ", ".join([*(f"raises_{i}" for i in range(5)), "weak", "maybe"])
    repo.write("app/main.py", f"from app.helpers import {names}\n\n\ndef run():\n{calls}    return 0\n")
    repo.commit("run everything")
    report = review(repo.path, "HEAD~1..HEAD")
    sid = next(c.id for c in report.changed if c.id.endswith(":run:Function"))
    lines = contract_lines(report.context, sid)
    assert len(lines) == 6  # the header and five of the seven callees
    assert "`weak`" in lines[1] or "`maybe`" in lines[1]  # a weak spot or a None return before a plain raise
    assert {"`weak`", "`maybe`"} <= {w for ln in lines[1:3] for w in ("`weak`", "`maybe`") if w in ln}


# ── library facts: one table, read through each file's imports, for consumers only ──────────────────────────────


def _contract(source: str, name: str, libraries=None):
    import ast

    from code_intel.constants import NodeKind
    from code_intel.models import Node
    from code_intel.review.contracts import contract_of
    from code_intel.review.libraries import LIBRARIES

    fn = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name)
    node = Node(f"app/x.py:{name}:Function", name, NodeKind.FUNCTION, "app/x.py", fn.lineno, fn.end_lineno)
    return contract_of(source.splitlines(), node, LIBRARIES if libraries is None else libraries)


def test_every_library_entry_names_its_public_source():
    from code_intel.review.libraries import LIBRARIES

    assert LIBRARIES and all(lib.name and lib.source.startswith("https://") for lib in LIBRARIES)
    # an entry names documented functions, never a whole module
    assert all(path for lib in LIBRARIES for path in lib.effects)


def test_a_library_call_is_known_through_the_files_imports_aliases_included():
    src = "import requests as rq\nimport os\n\n\ndef fetch(url):\n    os.remove(url)\n    return rq.get(url)\n"
    assert _contract(src, "fetch").effects == ("changes the filesystem (line 6)", "calls the network (line 7)")


def test_a_local_name_that_shadows_a_library_is_not_that_library():
    src = "def collect(items):\n    requests = []\n    requests.append(items)\n    return requests\n"
    shadow = "import requests\n\n\ndef keep(requests):\n    return requests.get(1)\n"
    assert _contract(src, "collect").effects == () and _contract(shadow, "keep").effects == ()


def test_a_context_bound_name_is_read_from_any_import_form():
    plain = "import flask\n\n\ndef who():\n    return flask.request.args\n"
    deep = "from flask.globals import request\n\n\ndef who():\n    return request.args\n"
    for src in (plain, deep):
        assert _contract(src, "who").needs == ("a request context (flask: uses request)",)
    app = "from flask import current_app, request\n\n\ndef cfg():\n    return current_app.config, request.args\n"
    assert _contract(app, "cfg").needs == ("an app context (flask: uses current_app)", "a request context (flask: uses request)")


def test_a_library_member_its_docs_give_no_effect_has_none():
    src = (
        "import requests\nimport shutil\nimport subprocess\n\n\n"
        "def setup(cmd):\n    s = requests.Session()\n    tool = shutil.which(cmd)\n"
        "    err = subprocess.CalledProcessError(1, cmd)\n    return s, tool, err\n"
    )
    assert _contract(src, "setup").effects == ()


def test_a_repositorys_own_names_include_src_layouts_at_any_depth():
    from code_intel.review.libraries import own_names

    paths = [
        "shop/__init__.py", "shop/api.py", "setup.py", "src/billing/_api.py", "packages/core/src/ledger/__init__.py",
        "src/ns/pkg/mod.py", "src/single.py", "docs/conf.py", "web/src/app.ts",
    ]  # fmt: skip
    # a root folder without __init__.py (docs/) is not a package; a TypeScript src/ provides no Python name
    assert own_names(paths) == {"shop", "setup", "billing", "ledger", "ns", "single"}


def test_a_library_reviewing_itself_is_not_its_own_consumer():
    from code_intel.review.libraries import active

    src = "import requests\n\n\ndef send(url):\n    return requests.get(url)\n"
    own = active({"requests"})
    assert all(lib.name != "requests" for lib in own)
    assert _contract(src, "send", own).effects == ()
