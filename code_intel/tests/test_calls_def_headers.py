"""Calls and values in the header of a def or class: ``db=Depends(get_db)``, ``Annotated[int, Query()]``."""

from __future__ import annotations

from code_intel.tests.graph_fixture import build_python_graph

LIB = "def Depends(f=None): ...\n\n\ndef Query(n=0): ...\n\n\ndef get_db(): ...\n\n\ndef mixin(base): ...\n\n\nclass Base: ...\n"
APP = """from typing import Annotated

from lib import Base, Depends, Query, get_db, mixin


def default(db=Depends(get_db)): ...


async def annotated(db: Annotated[int, Depends(get_db)], q: Annotated[int, Query(1)] = 1): ...


def returned() -> Annotated[int, Query(2)]: ...


def plain(db=get_db, base: Base = None): ...


class Model(mixin(Base)):
    size: int = Query(3)

    def method(self, q: int = Query(4)): ...


def hides(Query=Query(5)): ...


def around():
    def inner(q=Query(6)): ...

    return inner
"""


def _uses(root, files: dict[str, str]) -> dict[str, set[str]]:
    """Who in app.py calls or refers to what; the file itself is "app.py"."""
    found: dict[str, set[str]] = {}
    for e in build_python_graph(root, files, dead_code=False).iter_edges():
        if e.type.value in ("CALLS", "REFERENCES") and e.source_id.startswith("app.py"):
            verb = "calls" if e.type.value == "CALLS" else "built by" if e.metadata.get("built_by") else "uses"
            found.setdefault(e.source_id.split(":")[1], set()).add(f"{verb} {e.target_id.split(':')[1]}")
    return found


def test_what_runs_the_def_calls_what_its_header_calls(tmp_path):
    """Python evaluates defaults and annotations as it runs the ``def``: the call is the enclosing scope's, once, and none of
    the function's own calls makes it. The function still depends on it."""
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": APP}) == {
        "app.py": {"calls Depends", "calls Query", "calls mixin"},
        "default": {"built by Depends", "uses get_db"},
        "annotated": {"built by Depends", "built by Query", "uses get_db"},
        "returned": {"built by Query"},
        "plain": {"uses get_db"},
        "Model": {"built by mixin", "calls Query", "uses Base"},
        "Model.method": {"built by Query"},
        "hides": {"built by Query"},
        "around": {"calls Query", "uses around.inner"},
        "around.inner": {"built by Query"},
    }


def test_nothing_calls_what_an_unevaluated_annotation_holds(tmp_path):
    app = (
        "from __future__ import annotations\n\nfrom typing import Annotated\n\nfrom lib import Depends, Query\n\n\n"
        "def f(q: Annotated[int, Query(1)] = Depends()) -> Annotated[int, Query(2)]: ...\n"
    )
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app}) == {
        "app.py": {"calls Depends"},
        "f": {"built by Depends", "built by Query"},
    }


def test_a_method_of_a_class_in_a_function(tmp_path):
    app = "from lib import Query\n\n\ndef make():\n    class Local:\n        def run(self, q=Query(1)): ...\n\n    return Local\n"
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app}) == {
        "make": {"uses make.Local"},
        "make.Local": {"calls Query"},
        "make.Local.run": {"built by Query"},
    }


def test_a_decorated_function_depends_on_its_decorator(tmp_path):
    app = (
        "from lib import Depends, Query, get_db\n\n\n@Depends\ndef bare(): ...\n\n\n@Query(get_db)\ndef made(): ...\n\n\n"
        "class A:\n    @Depends\n    def m(self): ...\n"
    )
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app}) == {
        "app.py": {"calls Depends", "calls Query"},
        "bare": {"built by Depends"},
        "made": {"built by Query", "uses get_db"},
        "A": {"calls Depends"},
        "A.m": {"built by Depends"},
    }


def test_a_name_is_handed_over_through_a_type_alias(tmp_path):
    """``SessionDep = Annotated[...]`` stands for the annotation, in the file itself, in another one, and in an alias of it."""
    deps = (
        "from typing import Annotated, Optional\n\nfrom lib import Depends, get_db\n\nSessionDep = Annotated[int, Depends(get_db)]\n"
        "MaybeSession = Optional[SessionDep]\nPlain = Optional[int]\n\n\ndef same(db: SessionDep): ...\n"
    )
    app = (
        "import deps\nfrom deps import MaybeSession, Plain, SessionDep as Session\n\n\ndef read(db: Session): ...\n\n\n"
        "def maybe(*, db: MaybeSession = None): ...\n\n\ndef dotted(db: deps.SessionDep): ...\n\n\ndef plain(n: Plain): ...\n\n\n"
        "def returned() -> Session: ...\n\n\nclass Routes:\n    def item(self, db: Session): ...\n"
    )
    files = {"lib.py": LIB, "deps.py": deps, "app.py": app}
    handed = {"built by Depends", "uses get_db"}
    assert _uses(tmp_path / "repo", files) == {
        "read": handed,
        "maybe": handed,
        "dotted": handed,
        "returned": handed,
        "Routes.item": handed,
    }
    graph = build_python_graph(tmp_path / "again", files, dead_code=False)
    assert ("deps.py:same:Function", "lib.py:get_db:Function") in {(e.source_id, e.target_id) for e in graph.iter_edges()}


def test_a_text_that_is_a_value_or_metadata_names_no_type(tmp_path):
    forms = {
        '"Dep"': True,
        'Literal["Dep"]': False,
        'Annotated[str, "Dep"]': False,
        'Annotated["Dep", "x"]': True,
        'Optional[Literal["Dep", "x"]]': False,
        'Literal["Dep"] | Dep': True,
        't.Literal["Dep"]': False,
        'One["Dep"]': False,
        'Mine["Dep"]': True,  # no typing name: a class of the project
        "Kind": False,  # an alias of a Literal
    }
    app = (
        "import typing as t\nfrom typing import Annotated, Literal, Optional\nfrom typing import Literal as One\n\n"
        "from lib import Depends, get_db\n\nDep = Annotated[int, Depends(get_db)]\nKind = Optional[Literal['Dep']]\n\n\nclass Mine: ...\n"
        + "".join(f"\n\ndef read{n}(k: {annotation}): ...\n" for n, annotation in enumerate(forms))
    )
    uses = _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app})
    found = {form: {"uses get_db", "built by Depends"} & uses.get(f"read{n}", set()) for n, form in enumerate(forms)}
    assert found == {form: {"uses get_db", "built by Depends"} if named else set() for form, named in forms.items()}


def test_the_alias_is_found_through_its_package_and_any_number_of_re_exports(tmp_path):
    alias = "from typing import Annotated\n\nfrom lib import Depends, get_db\n\nSessionDep = Annotated[int, Depends(get_db)]\n"
    passed_on = {f"shop/m{n}.py": f"from shop.m{n + 1} import SessionDep\n" for n in range(7)}
    app = (
        "import shop.deps\nimport shop.around\nfrom shop.m0 import SessionDep\n\n\ndef dotted(db: shop.deps.SessionDep): ...\n\n\n"
        "def far(db: SessionDep): ...\n\n\ndef nowhere(db: shop.around.SessionDep): ...\n"
    )
    circle = {"shop/around.py": "from shop.back import SessionDep\n", "shop/back.py": "from shop.around import SessionDep\n"}
    files = {"lib.py": LIB, "shop/__init__.py": "", "shop/deps.py": alias, "shop/m7.py": alias, **passed_on, **circle, "app.py": app}
    handed = {"built by Depends", "uses get_db"}
    assert _uses(tmp_path / "repo", files) == {"dotted": handed, "far": handed}


def test_a_name_of_the_class_body_hides_the_module_s(tmp_path):
    app = (
        "from lib import Query\n\n\ndef helper(): ...\n\n\nclass A:\n    def helper(): ...\n\n    def m(self, n=helper()): ...\n\n\n"
        "class B:\n    def m(self, n=helper()): ...\n\n    def helper(self): ...\n"
    )
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app}) == {
        "A": {"calls A.helper"},
        "A.m": {"built by A.helper"},
        "B": {"calls helper"},
        "B.m": {"built by helper"},
    }


def test_what_a_decorator_is_handed_is_the_function_s(tmp_path):
    """``@router.get("/", dependencies=[Depends(get_db)])``: the route uses ``get_db``, not only its file."""
    app = "from lib import Depends, get_db\nfrom web import router\n\n\n@router.get('/', dependencies=[Depends(get_db)])\ndef read(): ...\n"
    assert _uses(tmp_path / "repo", {"lib.py": LIB, "app.py": app}) == {
        "app.py": {"calls Depends"},
        "read": {"built by Depends", "uses get_db"},
    }
