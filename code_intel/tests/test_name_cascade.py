"""Name-keyed cascade helpers."""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.name_cascade import (
    ChangedNames,
    GraphBindings,
    changed_definition_names,
    changed_directory_names,
    files_mentioning,
    graph_definitions,
    module_names,
    parsed_definitions,
)

CONST, CLASS, FUNC = NodeKind.CONSTANT, NodeKind.CLASS, NodeKind.FUNCTION

CART = (
    "TAX_RATE = 0.2\n"
    "items: list = []\n"
    "console = Console()\n\n\n"
    "class Cart:\n"
    '    """Use it as:\n\ndef helper():\n    pass\n"""\n\n'
    "    def __init__(self):\n        self.x = 1\n\n"
    "    async def checkout(self):\n        return 1\n\n\n"
    "def total():\n    inner = 3\n"
)


def test_parsed_definitions_are_what_a_build_puts_in_the_graph(tmp_path) -> None:
    """The parser's own view: a ``def`` line in a docstring is no definition, and a file the build skips (a parse error, a missing file)
    has none. A method (``checkout``) binds no name another file can import or call bare, so it is none either."""
    files = {"shop/__init__.py": "", "shop/cart.py": CART, "shop/broken.py": "def total(:\n"}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    variables = {("items", NodeKind.VARIABLE), ("console", NodeKind.VARIABLE)}
    assert parsed_definitions(tmp_path, "shop/cart.py") == {("TAX_RATE", CONST), ("Cart", CLASS), ("total", FUNC), *variables}
    for path in ("shop/cart.py", "shop/broken.py"):
        assert graph_definitions(graph, {path}) == {path: parsed_definitions(tmp_path, path)}
    assert parsed_definitions(tmp_path, "shop/missing.py") == set()


def test_module_names() -> None:
    assert module_names("shop/invoice/render.py") == {"render"}
    assert module_names("shop/invoice/__init__.py") == {"invoice"}
    assert module_names("README.md") == set()


def test_changed_names_added_removed_and_modules(tmp_path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop/cart.py").write_text("def total():\n    pass\ndef discount():\n    pass\n")
    (tmp_path / "shop/reminders.py").write_text("def format_reminder_text():\n    pass\n")
    old = {"shop/cart.py": {("total", FUNC), ("add_item", FUNC)}}
    names = changed_definition_names(
        old, tmp_path, present_files={"shop/cart.py", "shop/reminders.py"},
        added_or_gone_files={"shop/reminders.py"}, old_files={"shop/cart.py"},
    )
    # add_item removed, discount added, format_reminder_text added, module "reminders" added.
    assert names == ChangedNames(frozenset({"add_item", "discount", "format_reminder_text"}), frozenset({"reminders"}))


def test_changed_directory_names_are_the_directories_a_change_creates_or_empties() -> None:
    old = {"shop/cart.py", "shop/tax/rates.py", "shop/tax/zones.py", "docs/index.md", "setup.py"}
    assert changed_directory_names(old, {"extkit/zz_mod.py", "shop/tax/vat.py"}, set()) == {"extkit"}
    assert changed_directory_names(old, {"shop/api/v1/routes.py"}, set()) == {"api", "v1"}
    assert changed_directory_names(old, set(), {"shop/tax/rates.py"}) == set()
    assert changed_directory_names(old, set(), {"shop/tax/rates.py", "shop/tax/zones.py"}) == {"tax"}
    # Any path counts here, but the refresh passes only the source files it re-reads, so editing docs/ cascades nothing.
    assert changed_directory_names(old, set(), {"docs/index.md"}) == {"docs"}
    assert changed_directory_names(old, {"setup2.py"}, {"setup.py"}) == set()  # top-level files: their stems count
    assert changed_directory_names(old, {"docs/safe-delete/index.md", ".github/ci.yml"}, set()) == set()  # no identifier


def test_body_only_change_has_no_changed_names(tmp_path) -> None:
    (tmp_path / "cart.py").write_text("def total():\n    return 2\n")
    assert not changed_definition_names({"cart.py": {("total", FUNC)}}, tmp_path, {"cart.py"}, set(), {"cart.py"})


def test_a_definition_that_changes_kind_changes_its_name(tmp_path) -> None:
    """A constant that becomes a function (or a class that becomes a function) keeps its name but not its kind."""
    (tmp_path / "cart.py").write_text("def RATE():\n    return 2\n\n\ndef Cart():\n    return 3\n")
    old = {"cart.py": {("RATE", CONST), ("Cart", CLASS)}}
    assert changed_definition_names(old, tmp_path, {"cart.py"}, set(), {"cart.py"}).definitions == {"RATE", "Cart"}


def test_an_edit_that_leaves_definitions_alone_changes_no_name(tmp_path) -> None:
    """Though the file sets module-level names: a regex over the source saw ``console`` as new on every edit of such a file, and re-did
    every file that mentions it. The graph has it as a variable, so it is new once."""
    (tmp_path / "cart.py").write_text("console = Console()\n\n\ndef total():\n    return 2\n")
    old = {"cart.py": {("total", FUNC), ("console", NodeKind.VARIABLE)}}
    assert not changed_definition_names(old, tmp_path, {"cart.py"}, set(), {"cart.py"})
    assert changed_definition_names({"cart.py": {("total", FUNC)}}, tmp_path, {"cart.py"}, set(), {"cart.py"}).definitions == {"console"}


def test_graph_definitions_are_module_scope_and_no_dunders() -> None:
    g = KnowledgeGraph()
    g.add_node(Node(id="shop/cart.py:Cart:Class", name="Cart", kind=NodeKind.CLASS, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.add:Method", name="Cart.add", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.__init__:Method", name="Cart.__init__", kind=NodeKind.METHOD,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:Cart.TAX:Constant", name="Cart.TAX", kind=NodeKind.CONSTANT,
                    file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:total:Function", name="total", kind=NodeKind.FUNCTION, file_path="shop/cart.py"))
    g.add_node(Node(id="shop/cart.py:total.inner:Function", name="inner", kind=NodeKind.FUNCTION,
                    file_path="shop/cart.py", metadata={"nested_in": "shop/cart.py:total:Function"}))
    g.add_node(Node(id="shop/x.py:y:Function", name="y", kind=NodeKind.FUNCTION, file_path="shop/x.py"))
    # a method, a class attribute and a def nested in a def bind no name outside their file
    assert graph_definitions(g, {"shop/cart.py"}) == {"shop/cart.py": {("Cart", CLASS), ("total", FUNC)}}


def test_a_method_added_or_removed_changes_no_name(tmp_path) -> None:
    """A method is reached through its class, never by its bare name: the files that can call it already have an
    edge into the changed file (subclasses, importers of the class), so the name cascade leaves ``get`` alone."""
    (tmp_path / "cart.py").write_text("class Cart:\n    def get(self):\n        return 1\n\n\ndef total():\n    return 2\n")
    old = {"cart.py": {("Cart", CLASS), ("total", FUNC)}}
    assert not changed_definition_names(old, tmp_path, {"cart.py"}, set(), {"cart.py"})
    (tmp_path / "cart.py").write_text("class Cart:\n    pass\n\n\ndef total():\n    return 2\n\n\ndef get():\n    return 3\n")
    assert changed_definition_names(old, tmp_path, {"cart.py"}, set(), {"cart.py"}).definitions == {"get"}


def test_files_mentioning_whole_identifiers(tmp_path) -> None:
    (tmp_path / "a.py").write_text("from shop.invoice.render import render_invoice\n")
    (tmp_path / "b.py").write_text("x = prerender_invoice_x\n")
    (tmp_path / "c.py").write_text("print('render_invoice')\n")
    hits = files_mentioning(tmp_path, ChangedNames(frozenset({"render_invoice"})), ["a.py", "b.py", "c.py", "missing.py"])
    assert hits == {"a.py"}  # an import of the whole identifier; a string or a longer identifier binds nothing
    assert files_mentioning(tmp_path, ChangedNames(), ["a.py"]) == set()


def test_a_definition_name_counts_only_where_another_file_can_bind_it(tmp_path) -> None:
    """An added or removed module-scope name rebinds an import of it, and a bare call or decorator the call tracer
    may match by name alone (not a blocklisted builtin), and a member of a module the file imports (it may re-export
    the name). An attribute of anything else, a parameter, a local, a comment, a string, or a bare base the file does
    not import (heritage resolves only the file's own names and imports) binds nothing.
    A module stem counts in an import, as a member of what an import binds, and in a text that is a path."""
    files = {
        "attr.py": "def f(d):\n    return d.render_total(1)\n",
        "local.py": "def f(render_total):\n    x = render_total\n    return x  # render_total\n",
        "string.py": 'NAME = "render_total"\n',
        "base.py": "class C(render_total):\n    pass\n",
        "builtin_call.py": "def f(x):\n    return len(x)\n",
        "bare.py": "def f():\n    return render_total(1)\n",
        "decorated.py": "@render_total\ndef f():\n    pass\n",
        "imported.py": "from shop.helpers import render_total\n",
        "multiline.py": '"""Helpers."""\nfrom shop.helpers import (\n    fmt,  # import order: see (a)\n    render_total,\n)\n',
        "deferred.py": "def f():\n    from shop.helpers import render_total\n    return 1\n",
        "inline.py": "if TYPE_CHECKING: from shop.helpers import render_total\n",
        "builtin_import.py": "from shop.helpers import len\n",
        "pkg_attr.py": "import reminders\n\nreminders.send()\n",
        "stem_attr.py": "import shop\n\n\ndef f():\n    return shop.reminders.send()\n",
        "stem_text.py": 'import importlib\n\nREMIND = importlib.import_module("shop.reminders")\n',
        "stem_of_a_parameter.py": "def f(shop):\n    return shop.reminders.send()\n",
        "stem_word.py": '"""Sends reminders, see shop/reminders.py."""\n\n\ndef f(reminders):\n    return len(reminders)  # reminders\n',
        # a member of a module the file imports, which may re-export it; not a member of a parameter
        "module_member.py": "import shop.api as api\n\nHANDLER = api.render_total\n",
        "from_module_member.py": "from shop import api\n\n\ndef f():\n    return api . render_total(1)\n",
        "dotted_member.py": "import shop.api\n\nshop.api.render_total(1)\n",
        "param_member.py": "def f(api):\n    return api.render_total(1)\n",
        "continued_from.py": "from \\\nshop.helpers import render_total\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    names = ChangedNames(frozenset({"render_total", "len"}), frozenset({"reminders"}))
    hits = files_mentioning(tmp_path, names, sorted(files))
    assert hits == {"bare.py", "decorated.py", "imported.py", "multiline.py", "deferred.py", "inline.py",
                    "builtin_import.py", "pkg_attr.py", "stem_attr.py", "stem_text.py", "module_member.py", "from_module_member.py",
                    "dotted_member.py", "continued_from.py"}



def test_a_name_counts_only_as_a_whole_identifier_wherever_it_stands(tmp_path) -> None:
    """The scan finds a name as a whole identifier at the text's start or end, next to another changed name, and with
    whitespace or a line break before its call's ``(``; never inside a longer identifier, ASCII or not."""
    files = {
        "first.py": "render_total()\n",
        "split_call.py": "x = (render_total\n     (1))\n",
        "spaced_decorator.py": "@ render_total\ndef f():\n    pass\n",
        "shorter_name.py": "y = render_total.cache\nz = render (2)\n",
        "longer.py": "x = render_total_v2(1)\ny = prerender_total(2)\n",
        "unicode.py": "x = \u00f1render_total(1)\ny = render_total\u00e9(2)\n",
        "last.py": "x = 1; y = render_total",
        "attribute_first.py": "y = render_total.cache\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    names = ChangedNames(frozenset({"render_total", "render"}))
    hits = files_mentioning(tmp_path, names, sorted(files))
    assert hits == {"first.py", "split_call.py", "spaced_decorator.py", "shorter_name.py"}


CART_CLASS = "class Cart:\n    def total(self):\n        return 1\n"
REACHED = {
    "shop/core/__init__.py": "",
    "shop/core/cart.py": CART_CLASS,
    # an unchanged subclass, and a file whose only edge goes to it: the inherited method reaches x.py through a.py
    "shop/a.py": "from shop.core.cart import Cart\n\n\nclass Basket(Cart):\n    pass\n",
    "shop/x.py": "from shop.a import Basket\n\n\ndef x():\n    return Basket().get()\n",
    # a return type declared in a third file
    "shop/make.py": "from shop.core.cart import Cart\n\n\ndef make_cart() -> Cart:\n    return Cart()\n",
    "shop/c.py": "from shop.make import make_cart\n\n\ndef go():\n    return make_cart().get()\n",
}


def test_a_method_added_or_removed_reaches_its_callers_without_the_name_cascade(tmp_path) -> None:
    """The name cascade leaves methods alone, so files that reach a new or removed method only through a type (a
    subclass another unchanged file declares, a return type declared in a third file) are re-resolved by the
    type-source cascade alone: each step must equal a full build."""

    def seed(repo: Repo) -> None:
        for path, text in REACHED.items():
            repo.write(path, text)

    def cart(text: str):
        return lambda repo: repo.write("shop/core/cart.py", text)

    with_get = CART_CLASS + "\n    def get(self):\n        return 2\n"
    steps = [("seed", seed), ("add_get", cart(with_get)), ("drop_get", cart(CART_CLASS))]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict
        assert not step.db_diff


KIND_CONSTS = "RENDER = 1\nBUILD = 2\nMAKE = 3\n"
KIND_DEFS = "def RENDER():\n    return 1\n\n\nclass BUILD:\n    pass\n\n\ndef MAKE():\n    return 3\n"


def test_a_name_that_changes_kind_counts_as_changed(tmp_path) -> None:
    """``RENDER = 1`` becoming ``def RENDER()`` keeps the name, yet an unimported bare ``RENDER()`` elsewhere gains a
    candidate: the name-only tier indexes functions and classes, not constants. A bare ``MAKE()`` that reached the
    only other ``MAKE`` becomes ambiguous. Each step must equal a full build."""
    files = {
        "shop/__init__.py": "",
        "shop/helpers.py": KIND_CONSTS,
        "shop/other.py": "def MAKE():\n    return 30\n",
        "shop/bare_call.py": "def f():\n    return RENDER()\n",
        "shop/bare_class.py": "def f():\n    return BUILD()\n",
        "shop/bare_ambiguous.py": "def f():\n    return MAKE()\n",
    }

    def seed(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    def helpers(text: str):
        return lambda repo: repo.write("shop/helpers.py", text)

    steps = [("seed", seed), ("to_defs", helpers(KIND_DEFS)), ("to_consts", helpers(KIND_CONSTS)),
             ("to_defs_again", helpers(KIND_DEFS))]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict
        assert not step.db_diff


DIRS_SEED = {
    "shop/__init__.py": "",
    "src/app/__init__.py": "",
    "user_top_ns.py": "import extkit\n\n\ndef f():\n    return extkit.helper_fn()\n",
    "src/app/user_src_ns.py": "import srcext\n\n\ndef f():\n    return srcext.helper_fn()\n",
    "user_nested.py": "from shop import newns\n\n\ndef f():\n    return newns\n",
    **{f"filler{i}.py": f"def g{i}():\n    return {i}\n" for i in range(8)},
}
DIRS_GAINED = {  # each directory's first file; the modules define a name no importer mentions
    "extkit/zz_mod.py": "def zz_only():\n    return 1\n",
    "src/srcext/zz_mod.py": "def zz_only():\n    return 1\n",
    "shop/newns/zz_mod.py": "def zz_only():\n    return 1\n",
}


def test_a_directory_that_gains_its_first_file_or_loses_its_last_counts_as_a_changed_module(tmp_path) -> None:
    """``import extkit`` binds an external module until a folder ``extkit/`` holds a file, and no edited file is
    called ``extkit``: the first module of a namespace package is ``extkit/zz_mod.py``. The same holds for a
    namespace package under a src/ root and a namespace subpackage (``from shop import newns``). Each step must equal
    a full build, the lost directories as much as the new ones."""

    def seed(repo: Repo) -> None:
        for path, text in DIRS_SEED.items():
            repo.write(path, text)

    def gain(repo: Repo) -> None:
        for path, text in DIRS_GAINED.items():
            repo.write(path, text)

    def lose(repo: Repo) -> None:
        for path in DIRS_GAINED:
            (repo.path / path).unlink()

    steps = [("seed", seed), ("gain", gain), ("lose", lose), ("gain_again", gain)]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict, step.name
        assert not step.db_diff, step.name


HELPERS = "def fmt(x):\n    return str(x)\n"
BINDINGS = {
    "shop/__init__.py": "",
    "shop/helpers.py": HELPERS,
    "shop/other.py": "def render_total(x):\n    return -x\n",
    # imports that reach the changed module: directly, relatively, through a module re-exporting it by a star import
    "shop/reexp/__init__.py": "from .inner import *  # noqa\n",
    "shop/reexp/inner.py": "from shop.helpers import fmt, render_total  # noqa\n",
    "shop/via_chain.py": "from shop.reexp import render_total\n\n\ndef f():\n    return render_total(1)\n",
    "shop/rel.py": "from .helpers import render_total\n",
    # names bound some way a definition elsewhere cannot change: an unrelated module, outside the repo, its own def
    "shop/from_other.py": "from shop.other import render_total\n\n\ndef f():\n    return render_total(2)\n",
    "shop/external.py": "from extlib import render_total\n\n\ndef f():\n    return render_total(3)\n",
    "shop/own_def.py": "def render_total(x):\n    return x\n\n\ndef f():\n    return render_total(4)\n",
    # bare calls the call tracer may match by name: unbound, or bound by an assignment (not a def or an import)
    "shop/bare.py": "def f():\n    return render_total(5)\n",
    "shop/assigned.py": "render_total = print\n\n\ndef f():\n    return render_total(6)\n",
}


def test_graph_bindings_count_an_import_only_through_a_changed_module(tmp_path) -> None:
    """An import of a changed name counts when its module is the changed one or re-exports from it, the chain followed
    to its end; one from an unrelated module or from outside the repository does not. A bare call counts only where
    the file binds the name neither by a top-level definition nor by a module-scope import."""
    graph = build_python_graph(tmp_path, BINDINGS)
    names = ChangedNames(frozenset({"render_total"}))
    bindings = GraphBindings.of(graph, names, {"shop/helpers.py"})
    assert bindings.importers == {"shop/reexp/inner.py", "shop/via_chain.py", "shop/rel.py"}
    assert bindings.bound["shop/own_def.py"] == {"render_total"}
    candidates = sorted(set(BINDINGS) - {"shop/helpers.py"})
    hits = files_mentioning(tmp_path, names, candidates, bindings=bindings)
    assert hits == {"shop/reexp/inner.py", "shop/via_chain.py", "shop/rel.py", "shop/bare.py", "shop/assigned.py"}
    assert hits < files_mentioning(tmp_path, names, candidates)  # the text rule keeps every one of them


AMBIGUOUS = {
    **BINDINGS,
    # make_receipt has one definition until helpers.py adds a second: a bare call of it elsewhere turns from resolved
    # to ambiguous and back, while own_unique.py keeps calling its own copy
    "shop/own_unique.py": "def make_receipt(x):\n    return [x]\n\n\ndef f():\n    return make_receipt(7)\n",
    "shop/bare_unique.py": "def f():\n    return make_receipt(8)\n",
    "shop/assigned_unique.py": "make_receipt = print\n\n\ndef f():\n    return make_receipt(9)\n",
}


def test_files_the_graph_rule_drops_keep_their_graph_and_the_kept_ones_follow_the_change(tmp_path) -> None:
    """A refresh skips the importers of an unrelated module, a file's own definition, an outside import; it still
    re-resolves a bare call whose name-only match turns ambiguous (or back), and an import through a re-export chain.
    Each step must equal a full build."""

    def seed(repo: Repo) -> None:
        for path, text in AMBIGUOUS.items():
            repo.write(path, text)

    def helpers(text: str):
        return lambda repo: repo.write("shop/helpers.py", text)

    total = HELPERS + "\n\ndef render_total(x):\n    return x\n"
    both = total + "\n\ndef make_receipt(x):\n    return x\n"
    steps = [("seed", seed), ("add_both", helpers(both)), ("drop_receipt", helpers(total))]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict
        assert not step.db_diff


ALIASES = {
    "shop/__init__.py": "",
    "shop/pkg/__init__.py": "from .impl import helper as assist  # noqa\n",
    "shop/pkg/impl.py": "def other():\n    return 0\n",
    "shop/pkg2/__init__.py": "from shop.pkg import assist as aid  # noqa\n",
    "shop/uses_alias.py": "from shop.pkg import assist\n\n\ndef f():\n    return assist\n",
    "shop/uses_chain.py": "from shop.pkg2 import aid\n\n\ndef f():\n    return aid\n",
    **{f"shop/filler{i}.py": f"def g{i}():\n    return {i}\n" for i in range(8)},
}


def test_an_import_of_a_changed_name_under_an_alias_follows_the_change(tmp_path) -> None:
    """``from .impl import helper as assist`` re-exports ``helper`` as ``assist``: when impl.py gains ``helper``, an
    unchanged ``from shop.pkg import assist`` resolves to it instead of the package, though it never names ``helper``.
    An alias of the alias (``assist as aid``) follows too. Each step must equal a full build."""

    def seed(repo: Repo) -> None:
        for path, text in ALIASES.items():
            repo.write(path, text)

    def impl(text: str):
        return lambda repo: repo.write("shop/pkg/impl.py", text)

    with_helper = ALIASES["shop/pkg/impl.py"] + "\n\ndef helper():\n    return 1\n"
    steps = [("seed", seed), ("add", impl(with_helper)), ("drop", impl(ALIASES["shop/pkg/impl.py"])),
             ("add_again", impl(with_helper))]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict, step.name
        assert not step.db_diff, step.name


def test_a_bare_call_counts_only_where_the_syntax_has_one(tmp_path) -> None:
    """``render_total(`` in a string, a comment, or a ``def``/``class`` line of that name is no call the tracer can
    match by name. A real call counts wherever it stands (an f-string, a lambda, a decorator call), and so does a
    class pattern in a ``case``. A file that does not parse keeps the text's verdict."""
    files = {
        "in_string.py": 'HELP = "call render_total(x) to sum"\n',
        "in_comment.py": "def f():\n    return 1  # was render_total(1)\n",
        "method_def.py": "class Cart:\n    def render_total(self):\n        return 1\n",
        "class_def.py": "class render_total(object):\n    pass\n",
        "fstring.py": 'def f(x):\n    return f"{render_total(x)}"\n',
        "lambda.py": "g = lambda x: render_total(x)\n",
        "decorator_call.py": "@render_total(1)\ndef f():\n    pass\n",
        "case_pattern.py": "def f(x):\n    match x:\n        case render_total():\n            return 1\n",
        "unparsed.py": "def f(:\n    render_total(1)\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    hits = files_mentioning(tmp_path, ChangedNames(frozenset({"render_total"})), sorted(files))
    assert hits == {"fstring.py", "lambda.py", "decorator_call.py", "case_pattern.py", "unparsed.py"}
