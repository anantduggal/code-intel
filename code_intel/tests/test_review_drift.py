"""Design drift (``code_intel.review.drift``): a changed function that does a common job differently from its siblings.

A small synthetic service package: three request handlers that share a base class all validate, run in a transaction,
catch the database error and log it; three routes registered with one decorator all check auth first. Planted drifts
must be noted with two or more sibling sites cited; the negative controls must stay silent.
"""

from __future__ import annotations

import ast

import pytest

from code_intel.review import neighbours
from code_intel.review.drift import practices
from code_intel.review.engine import review

PYPROJECT = '[project]\nname = "svc"\nversion = "0.1"\n'


@pytest.fixture(autouse=True)
def structural_only():
    """These specs pin the structural siblings: no embedding model, even where one is installed."""
    neighbours.use_embedder(None)
    yield


DB = """\
class DatabaseError(Exception):
    pass


class Database:
    def transaction(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run(self, request):
        return request
"""

HANDLER = """\
import logging

from svc.db import Database, DatabaseError

log = logging.getLogger(__name__)


class Handler:
    db = Database()

    def handle(self, request):
        raise NotImplementedError
"""


def handler_class(name: str, body_extra: str = "") -> str:
    """One handler that follows the package's practice."""
    return f'''

class {name}(Handler):
    def handle(self, request):
        if not request:
            raise ValueError("empty request")
        try:
            with self.db.transaction():
                return self.db.run(request){body_extra}
        except DatabaseError:
            log.exception("{name} failed")
            raise
'''


ROUTES = """\
from svc.auth import require_auth
from svc.web import router


@router.get("/users")
def list_users(request):
    require_auth(request)
    return []


@router.get("/teams")
def list_teams(request):
    require_auth(request)
    return []


@router.get("/projects")
def list_projects(request):
    require_auth(request)
    return []
"""

AUTH = "def require_auth(request):\n    return True\n"
WEB = "class Router:\n    def get(self, path):\n        return lambda f: f\n\n\nrouter = Router()\n"


@pytest.fixture
def svc(git_repo):
    repo = git_repo("svc")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("svc/__init__.py", "")
    repo.write("svc/db.py", DB)
    repo.write("svc/auth.py", AUTH)
    repo.write("svc/web.py", WEB)
    repo.write("svc/routes.py", ROUTES)
    repo.write("svc/handlers.py", HANDLER + handler_class("CreateUser") + handler_class("DeleteUser") + handler_class("ListUsers"))
    repo.commit("service")
    return repo


def _append(repo, path: str, text: str) -> None:
    p = repo.path / path
    p.write_text(p.read_text() + text)
    repo.commit(f"edit {path}")


def _drift(repo):
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "design-drift"]


def test_a_new_handler_without_the_usual_practice_is_noted_with_sibling_sites(svc):
    _append(
        svc,
        "svc/handlers.py",
        """

class UpdateUser(Handler):
    def handle(self, request):
        return self.db.run(request)
""",
    )
    [f] = _drift(svc)
    assert f.symbol.endswith("UpdateUser.handle:Method") and f.severity == "info" and "design" in f.tags
    assert [x["family"] for x in f.facts["practices"]] == ["errors", "context", "validation"]  # one per family, at most 3
    assert f.facts["siblings"] == 3  # the three handlers; the abstract base method is no example
    assert all(x["support"] == 3 for x in f.facts["practices"])
    assert len(f.evidence) == 6  # two sibling sites cited per practice
    assert all(e.path == "svc/handlers.py" and e.line and "UpdateUser" not in e.note for e in f.evidence)
    assert "does not do" in f.title and "with .db.transaction" in f.title


def test_a_new_handler_that_follows_the_practice_is_silent(svc):
    _append(svc, "svc/handlers.py", handler_class("UpdateUser"))
    assert _drift(svc) == []


def test_a_modified_handler_that_drops_its_transaction_is_noted_as_no_longer(svc):
    p = svc.path / "svc/handlers.py"
    text = p.read_text()
    old = 'class DeleteUser(Handler):\n    def handle(self, request):\n        if not request:\n            raise ValueError("empty request")\n        try:\n            with self.db.transaction():\n                return self.db.run(request)\n'
    new = 'class DeleteUser(Handler):\n    def handle(self, request):\n        if not request:\n            raise ValueError("empty request")\n        try:\n            return self.db.run(request)\n'
    assert old in text
    p.write_text(text.replace(old, new, 1))
    svc.commit("delete without a transaction")
    [f] = _drift(svc)
    assert [x["practice"] for x in f.facts["practices"]] == ["with:.db.transaction"]
    assert "no longer does" in f.title and len(f.evidence) == 2
    assert all("DeleteUser" not in e.note for e in f.evidence)  # the changed function never cites itself


def test_a_modified_handler_keeps_silent_about_what_it_never_did(git_repo):
    repo = git_repo("svc2")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("svc/__init__.py", "")
    repo.write("svc/db.py", DB)
    lean = """

class ListUsers(Handler):
    def handle(self, request):
        return self.db.run(request)
"""
    repo.write("svc/handlers.py", HANDLER + handler_class("CreateUser") + handler_class("DeleteUser") + lean)
    repo.commit("service")
    p = repo.path / "svc/handlers.py"
    p.write_text(p.read_text().replace("        return self.db.run(request)\n", "        return list(self.db.run(request))\n"))
    repo.commit("list returns a list")
    assert _drift(repo) == []  # the lean handler never followed the practice: not this change's drift


def test_a_new_route_without_the_shared_step_is_noted(svc):
    _append(
        svc,
        "svc/routes.py",
        """

@router.get("/admins")
def list_admins(request):
    return []
""",
    )
    [f] = _drift(svc)
    assert [(x["practice"], x["family"], x["support"]) for x in f.facts["practices"]] == [("call:require_auth", "calls", 3)]
    assert len(f.evidence) == 2 and {e.line for e in f.evidence} <= {7, 13, 19}  # the siblings' require_auth(...) lines
    assert all("same decorator `@router.get`" in e.fact for e in f.evidence)


def test_one_sibling_is_not_a_practice(git_repo):
    repo = git_repo("svc3")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("svc/__init__.py", "")
    repo.write("svc/db.py", DB)
    repo.write("svc/handlers.py", HANDLER + handler_class("CreateUser"))
    repo.commit("service")
    _append(
        repo, "svc/handlers.py", "\n\nclass UpdateUser(Handler):\n    def handle(self, request):\n        return self.db.run(request)\n"
    )
    assert _drift(repo) == []


def test_siblings_that_disagree_set_no_practice(git_repo):
    repo = git_repo("svc4")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("svc/__init__.py", "")
    repo.write("svc/db.py", DB)
    plain = "\n\nclass {n}(Handler):\n    def handle(self, request):\n        return self.db.run(request)\n"
    repo.write("svc/handlers.py", HANDLER + handler_class("CreateUser") + plain.format(n="DeleteUser") + plain.format(n="ListUsers"))
    repo.commit("service")
    _append(repo, "svc/handlers.py", plain.format(n="UpdateUser"))
    assert _drift(repo) == []  # 1 of 3 siblings uses a transaction: not the usual way


def test_test_functions_are_neither_targets_nor_siblings(svc):
    svc.write("tests/test_routes.py", "from svc.routes import list_users\n\n\ndef test_list_users():\n    assert list_users(None) == []\n")
    svc.commit("a test")
    assert _drift(svc) == []


def test_practices_read_from_a_body():
    fn = ast.parse("""
async def f(x, settings):
    if x is None:
        raise ValueError("x")
    try:
        async with session.begin():
            await g(settings.TIMEOUT)
    except (KeyError, store.Missing):
        logger.warning("no")
    def inner():
        os.environ["NOT_MINE"]
""").body[0]
    assert isinstance(fn, ast.AsyncFunctionDef)
    keys = set(practices(fn))
    assert {
        "async",
        "validate-early",
        "raise:ValueError",
        "with:session.begin",
        "config:settings",
        "catch:KeyError",
        "catch:Missing",
        "log:warning",
        "call:g",
    } <= keys
    assert "config:environ" not in keys  # nested functions are their own bodies


def test_a_call_inside_a_chain_is_kept():
    fn = ast.parse("""
def __init__(self, x):
    super().__init__(x)
    logging.getLogger(__name__).info("made")
""").body[0]
    assert isinstance(fn, ast.FunctionDef)
    keys = set(practices(fn))
    assert {"call:super().__init__", "log:info"} <= keys


def test_a_new_subclass_init_without_the_base_init_is_noted(git_repo):
    repo = git_repo("plugins")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("plug/__init__.py", "")
    sub = "\n\nclass {n}(Plugin):\n    def __init__(self, name):\n        super().__init__(name)\n        self.ready = True\n"
    base = "class Plugin:\n    def __init__(self, name):\n        self.name = name\n"
    repo.write("plug/plugins.py", base + "".join(sub.format(n=n) for n in ("Csv", "Json", "Xml")))
    repo.commit("plugins")
    _append(repo, "plug/plugins.py", "\n\nclass Yaml(Plugin):\n    def __init__(self, name):\n        self.ready = True\n")
    [f] = _drift(repo)
    assert f.symbol.endswith("Yaml.__init__:Method")
    assert [x["practice"] for x in f.facts["practices"]] == ["call:super().__init__"]
    assert len(f.evidence) == 2 and all("super().__init__(name)" in e.snippet for e in f.evidence)


def test_a_subclass_that_delegates_to_its_base_inherits_its_practice(git_repo):
    repo = git_repo("params")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("par/__init__.py", "")
    cls = "\n\nclass {n}(Param):\n    def __init__(self, name, kind=None):\n        if not name:\n            raise TypeError(name)\n        self.kind = kind\n"
    base = "class Param:\n    def __init__(self, name, kind=None):\n        if not name:\n            raise TypeError(name)\n        self.name = name\n"
    repo.write("par/params.py", base + "".join(cls.format(n=n) for n in ("Opt", "Arg")))
    repo.commit("params")
    _append(
        repo,
        "par/params.py",
        "\n\nclass Flag(Opt):\n    def __init__(self, name, kind=None):\n        super().__init__(name or 'flag', kind)\n",
    )
    assert _drift(repo) == []  # Flag checks nothing itself, but super().__init__ does


def test_a_self_call_the_class_does_not_have_is_no_practice(git_repo):
    repo = git_repo("reg")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("reg/__init__.py", "")
    deferred = "\n    @setup\n    def add_{n}(self, f):\n        self.record(f)\n"
    repo.write(
        "reg/core.py",
        "def setup(f):\n    return f\n\n\nclass Deferred:\n    def record(self, f):\n        return f\n"
        + "".join(deferred.format(n=n) for n in ("a", "b", "c"))
        + "\n\nclass Direct:\n    pass\n",
    )
    repo.commit("registry")
    _append(repo, "reg/core.py", "\n\nclass Direct2:\n    @setup\n    def add_d(self, f):\n        return f\n")
    assert _drift(repo) == []  # Direct2 has no record(): the siblings' self.record(...) step is not its practice


def test_a_call_on_a_local_object_is_no_practice(git_repo):
    repo = git_repo("writers")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("w/__init__.py", "")
    body = "\n\nclass {n}(Base):\n    def save(self, rows, dest):\n        fh = open(dest, 'w')\n        fh.write(str(rows))\n"
    repo.write(
        "w/writers.py",
        "class Base:\n    def save(self, rows, dest):\n        raise NotImplementedError\n"
        + "".join(body.format(n=n) for n in ("A", "B", "C")),
    )
    repo.commit("writers")
    _append(
        repo,
        "w/writers.py",
        "\n\nclass D(Base):\n    def save(self, rows, dest):\n        out = open(dest, 'w')\n        out.write(str(rows))\n",
    )
    assert _drift(repo) == []  # fh.write vs out.write: the receiver is each function's own local name


LEAN = "from svc.handlers import Handler\n\n\nclass {n}(Handler):\n    def handle(self, request):\n        return self.db.run({arg})\n"


def _move_legacy(svc, arg: str) -> None:
    """A lean handler that predates the change, then one commit that moves its class to another module and renames it."""
    svc.write("svc/legacy.py", LEAN.format(n="Legacy", arg="request"))
    svc.commit("legacy handler")
    (svc.path / "svc/legacy.py").unlink()
    svc.write("svc/archive.py", LEAN.format(n="Archived", arg=arg))
    svc.commit("move the legacy handler")


def test_a_method_moved_whole_into_another_class_is_not_new_code(svc):
    _move_legacy(svc, "request")
    assert _drift(svc) == []  # the same code, now Archived.handle: the repository's, not this change's


def test_an_added_method_with_a_removed_ones_name_but_new_code_is_checked(svc):
    _move_legacy(svc, "request or {}")
    [f] = _drift(svc)
    assert f.symbol == "svc/archive.py:Archived.handle:Method" and "does not do" in f.title


def test_a_sync_method_whose_interface_siblings_are_async_is_noted(git_repo):
    repo = git_repo("aio")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("aio/__init__.py", "")
    impl = "\n\nclass {n}(Source):\n    async def fetch(self, key):\n        return self.cache.get(key)\n"
    repo.write(
        "aio/sources.py",
        "class Source:\n    cache = {}\n\n    async def fetch(self, key):\n        raise NotImplementedError\n"
        + "".join(impl.format(n=n) for n in ("Disk", "Net", "Memory")),
    )
    repo.commit("sources")
    _append(repo, "aio/sources.py", "\n\nclass Static(Source):\n    def fetch(self, key):\n        return self.cache.get(key)\n")
    [f] = _drift(repo)
    assert f.symbol.endswith("Static.fetch:Method") and [x["practice"] for x in f.facts["practices"]] == ["async"]
