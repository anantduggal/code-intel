"""Call-graph adapters for agent A/B impact tasks: oracle output (Go callgraph TSV, SCIP) -> normalized JSON."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from eval.agent_ab import callgraph_go as cg
from eval.agent_ab import callgraph_scip as cs
from eval.agent_ab.callgraph_format import DefDraft, SourceFiles, name_defs

pytestmark = pytest.mark.measuring

GO_MINI = Path(__file__).resolve().parents[2] / "eval" / "agent_ab" / "testdata" / "callgraphs" / "go_mini"


def rows(graph) -> set[tuple[str, str, int]]:
    """(caller qual, callee qual, line) of every call row."""
    qual = {d["id"]: d["qual"] for d in graph.defs}
    return {(qual[c["caller"]], qual[c["callee"]], c["line"]) for c in graph.calls}


# -- the format ---------------------------------------------------------------------------------------------------


def test_a_qual_defined_twice_in_one_file_keeps_both_with_the_line_in_the_id():
    defs = name_defs(
        [
            DefDraft("a.rs", "T.from", 3, 5, False),
            DefDraft("a.rs", "T.from", 9, 11, False),
            DefDraft("b.rs", "T.from", 1, 2, False),
        ]
    )
    assert [d["id"] for d in defs] == [
        "a.rs::T.from@3",
        "a.rs::T.from@9",
        "b.rs::T.from",
    ]
    assert [d.get("dup", False) for d in defs] == [True, True, False]


def test_kind_is_method_when_the_qual_has_an_owner():
    defs = name_defs([DefDraft("a.go", "T.Get", 1, 2, False), DefDraft("a.go", "New", 3, 4, False)])
    assert [d["kind"] for d in defs] == ["method", "function"]


def test_cli_refuses_a_short_sha(tmp_path, capsys):
    argv = [
        "--repo",
        str(GO_MINI),
        "--tsv",
        str(GO_MINI / "static.tsv"),
        "--fixture",
        "m",
        "--repo-url",
        "u",
        "--sha",
        "abc",
        "--oracle",
        "o",
        "--made-by",
        "m",
        "--out",
        str(tmp_path / "x.json"),
    ]
    assert cg.main(argv) == 2
    assert "40-character" in capsys.readouterr().err


# -- Go -----------------------------------------------------------------------------------------------------------

PKGS = {
    "example.com/mini",
    "example.com/mini/sub",
    "example.com/mini_test",
    "gopkg.in/yaml.v3",
}


def test_go_method_names_lose_the_pointer_and_type_arguments():
    assert cg.split_name("(*example.com/mini.T[int]).Get", PKGS) == (
        "example.com/mini",
        "T.Get",
    )
    assert cg.split_name("(example.com/mini.T[K]).inc", PKGS) == (
        "example.com/mini",
        "T.inc",
    )
    assert cg.split_name("example.com/mini/sub.Map[[]int]", PKGS) == (
        "example.com/mini/sub",
        "Map",
    )


def test_go_import_paths_may_contain_dots():
    assert cg.split_name("gopkg.in/yaml.v3.Marshal", PKGS) == (
        "gopkg.in/yaml.v3",
        "Marshal",
    )


def test_go_generated_test_main_and_other_modules_are_not_first_party():
    assert cg.split_name("example.com/mini.test.main", PKGS) is None
    assert cg.split_name("fmt.Println", PKGS) is None


def test_go_closures_and_package_initialisers_are_callees_without_a_row():
    assert cg.callee_name("example.com/mini.init#1$2")[1] == "closure_callee"
    assert cg.callee_name("example.com/mini/sub.init")[1] == "package_initializer_callee"
    assert cg.callee_name("example.com/mini.init#1")[1] == "package_initializer_callee"
    assert cg.callee_name("(*example.com/mini.T).Get$bound") == (
        "(*example.com/mini.T).Get",
        "",
    )


def test_go_external_test_package_has_its_own_import_path():
    assert cg.import_path("example.com/mini", "x_test.go", "mini_test") == "example.com/mini_test"
    assert cg.import_path("example.com/mini", "sub/b.go", "sub") == "example.com/mini/sub"


@pytest.fixture(scope="module")
def go_graph():
    files = [cg.GoFile.from_json(r) for r in json.loads((GO_MINI / "defs.json").read_text())]
    # static.tsv is callgraph -algo=static -test output for go_mini, its checkout path replaced by /ROOT
    tsv = (GO_MINI / "static.tsv").read_text().splitlines(keepends=True)
    return cg.build(tsv, files, "example.com/mini", "/ROOT", SourceFiles(GO_MINI))


def test_go_defs_are_the_func_declarations_of_analysed_files(go_graph):
    assert {d["id"] for d in go_graph.defs} == {
        "a.go::New",
        "a.go::T.Get",
        "a.go::T.inc",
        "a.go::init",
        "a_test.go::TestGet",
        "sub/b.go::Helper",
        "sub/b.go::Map",
    }


def test_go_def_spans_the_func_keyword_to_the_closing_brace(go_graph):
    (get,) = [d for d in go_graph.defs if d["qual"] == "T.Get"]
    assert get == {
        "id": "a.go::T.Get",
        "file": "a.go",
        "qual": "T.Get",
        "line": 13,
        "end_line": 16,
        "kind": "method",
        "test": False,
    }


def test_go_test_files_hold_test_defs(go_graph):
    assert {d["qual"] for d in go_graph.defs if d["test"]} == {"TestGet"}


def test_go_calls_in_a_closure_belong_to_the_enclosing_declaration(go_graph):
    assert ("T.Get", "Helper", 14) in rows(go_graph)


def test_go_user_init_function_is_a_caller(go_graph):
    assert {("init", "Map", 21), ("init", "Helper", 22)} <= rows(go_graph)


def test_go_every_first_party_call_site_has_one_row(go_graph):
    assert rows(go_graph) == {
        ("New", "Helper", 10),
        ("T.Get", "Helper", 14),
        ("T.Get", "T.inc", 15),
        ("init", "Map", 21),
        ("init", "Helper", 22),
        ("TestGet", "New", 6),
        ("TestGet", "T.Get", 6),
    }
    assert len(go_graph.calls) == 7  # the test variant's repeated rows count once
    assert go_graph.notes["duplicate_site_rows"] >= 1


def test_go_sites_without_a_row_are_counted_by_reason(go_graph):
    assert dict(go_graph.dropped) == {
        "outside_func_declaration": 1,
        "closure_callee": 2,
        "package_initializer_callee": 2,
    }


def test_go_call_text_is_the_stripped_source_line(go_graph):
    for c in go_graph.calls:
        assert c["text"] == (GO_MINI / c["file"]).read_text().split("\n")[c["line"] - 1].strip()


def test_go_files_the_oracle_did_not_analyse_are_listed(go_graph):
    assert go_graph.extra_stats["files_not_analysed"] == {
        "build_constraints": 1,
        "dir_ignored_by_dot_dot_dot": 1,
    }


def _go_can_build() -> bool:
    """A Go toolchain whose build cache this process may write: ``go run`` needs one, and sandboxes often forbid the
    default cache (point GOCACHE at a writable directory to run the test there)."""
    go = shutil.which("go")
    if go is None:
        return False
    cache = subprocess.run([go, "env", "GOCACHE"], capture_output=True, text=True, check=False).stdout.strip()
    try:
        Path(cache).mkdir(parents=True, exist_ok=True)  # a fresh machine has none until the first build
        with tempfile.TemporaryFile(dir=cache):
            return True
    except OSError:
        return False


@pytest.mark.skipif(not _go_can_build(), reason="no Go toolchain with a writable build cache")
def test_go_defs_fixture_is_what_go_ast_reports():
    got = [
        {
            "file": f.file,
            "pkg": f.pkg,
            "skip": f.skip,
            "defs": [vars(d) for d in f.decls],
        }
        for f in cg.list_go_files(GO_MINI)
    ]
    assert got == json.loads((GO_MINI / "defs.json").read_text())


# -- SCIP: an in-memory index -------------------------------------------------------------------------------------


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num: int, payload: bytes) -> bytes:  # length-delimited
    return _varint(num << 3 | 2) + _varint(len(payload)) + payload


class ScipBuilder:
    """Writes a SCIP index for small source files: occurrences are placed by a unique hint on their line."""

    def __init__(self, root: Path):
        self.root, self.files, self.occs = root, {}, {}

    def add(self, rel: str, src: str) -> None:
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_text(src)
        self.files[rel], self.occs[rel] = src.splitlines(), []

    def _at(self, rel: str, name: str, hint: str, nth: int | None) -> tuple[int, int]:
        hits = [(i, ln.index(name)) for i, ln in enumerate(self.files[rel]) if hint in ln]
        assert nth is not None or len(hits) == 1, f"hint {hint!r} is not unique"
        return hits[nth or 0]

    def _occ(self, rel, symbol, name, hint, nth, roles, span):
        line, col = self._at(rel, name, hint, nth)
        msg = _field(1, b"".join(map(_varint, [line, col, col + len(name)]))) + _field(2, symbol.encode())
        if roles:
            msg += _varint(3 << 3) + _varint(roles)
        if span:
            last = span[1] - 1
            msg += _field(
                7,
                b"".join(map(_varint, [span[0] - 1, 0, last, len(self.files[rel][last])])),
            )
        self.occs[rel].append(msg)

    def define(
        self,
        rel: str,
        symbol: str,
        name: str,
        hint: str,
        span: tuple[int, int] | None = None,
        nth=None,
    ):
        """A definition; ``span`` = the item's first and last line (1-based), emitted as its enclosing_range."""
        self._occ(rel, symbol, name, hint, nth, 1, span)

    def ref(self, rel: str, symbol: str, name: str, hint: str, nth=None):
        self._occ(rel, symbol, name, hint, nth, 0, None)

    def write(self, tool: str, version: str) -> cs.ScipIndex:
        docs = b"".join(_field(2, _field(1, rel.encode()) + b"".join(_field(2, o) for o in occs)) for rel, occs in self.occs.items())
        meta = _field(2, _field(1, tool.encode()) + _field(2, version.encode())) + _field(3, b"file:///x")
        path = self.root / "index.scip"
        path.write_bytes(_field(1, meta) + docs)
        return cs.load_index(path)


# -- Rust ---------------------------------------------------------------------------------------------------------

P = "rust-analyzer cargo mini 0.1.0 lib/"


def test_rust_descriptors_read_backticked_impl_types():
    assert [(d.name, d.kind) for d in cs.descriptors(P + "impl#[`Foo<T>`][Tr]bar().")] == [
        ("lib", "namespace"),
        ("impl", "type"),
        ("Foo<T>", "type_parameter"),
        ("Tr", "type_parameter"),
        ("bar", "method"),
    ]


def test_rust_impl_method_qual_is_the_self_type_dot_name():
    assert cs.qual_of(P + "searcher/impl#[Searcher]search_path().") == (
        "Searcher.search_path",
        None,
    )
    assert cs.qual_of(P + "standard/impl#[StandardSink][Sink]matched().") == (
        "StandardSink.matched",
        None,
    )
    assert cs.qual_of(P + "impl#[`&'a mut S`][`Sink`]matched().") == ("S.matched", None)


def test_rust_trait_declaration_qual_is_the_trait_dot_name():
    assert cs.qual_of(P + "sink/Sink#matched().") == ("Sink.matched", None)


def test_rust_free_function_qual_is_its_name():
    assert cs.qual_of(P + "util/foo().") == ("foo", None)
    assert cs.qual_of(P + "util/foo(+1).") == ("foo", None)


def test_rust_nested_fn_folds_into_its_outermost_function():
    assert cs.qual_of(P + "impl#[S]search().inner().") == (
        "S.search",
        P + "impl#[S]search().",
    )
    assert cs.qual_of(P + "outer().mid().inner().") == ("outer", P + "outer().")


def test_rust_qual_of_refuses_a_non_function():
    with pytest.raises(ValueError):
        cs.qual_of(P + "Searcher#")


def test_rust_bare_type_drops_references_paths_and_generics():
    assert cs.bare_type("&'a mut grep::Sink<W>") == "Sink"
    assert cs.bare_type("Box<dyn Fn()>") == "Box"


def test_rust_attribute_block_is_the_items_own():
    lines = [
        "#[cfg(test)]",
        "mod tests {",
        "    #[test]",
        "    fn t() {}",
        '    #[tokio::test(flavor = "x")]',
        "    async fn u() {}",
        "    fn helper() {}",
        "}",
    ]
    assert cs._CFG_TEST.search(cs.attributes_before(lines, 1, 4))
    assert cs._TEST_ATTR.search(cs.attributes_before(lines, 3, 7))
    assert cs._TEST_ATTR.search(cs.attributes_before(lines, 5, 13))
    assert not cs._TEST_ATTR.search(cs.attributes_before(lines, 6, 7))  # stops at the previous item's `}`


def test_rust_file_opening_with_cfg_test_is_test_code():
    assert cs.starts_with_cfg_test(["//! tests", "#![cfg(test)]", "use x;"])
    assert not cs.starts_with_cfg_test(["use x;", "#![cfg(test)]"])


RUST_SRC = """\
pub struct Searcher;

impl Searcher {
    pub fn new() -> Searcher {
        helper();
        Searcher
    }

    pub fn search_path(&self) -> u32 {
        fn inner() -> u32 { helper() }
        let f = |x: u32| helper() + x;
        inner() + f(1)
    }
}

pub trait Sink {
    fn matched(&self) -> bool { helper() > 0 }
}

impl Sink for Searcher {
    fn matched(&self) -> bool { self.search_path() > 0 }
}

impl From<u8> for Searcher {
    fn from(_: u8) -> Searcher { Searcher::new() }
}

impl From<u16> for Searcher {
    fn from(_: u16) -> Searcher { Searcher }
}

pub fn helper() -> u32 { 1 }

static X: fn() -> u32 = helper;
static Y: u32 = helper();

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn t() { assert!(Searcher::new().matched()); }
}

macro_rules! gen {
    ($name:ident) => { fn $name() -> u32 { 2 } };
}
gen!(made);
"""


def _rust_index(root: Path) -> cs.ScipIndex:
    b, f = ScipBuilder(root), "src/lib.rs"
    b.add(f, RUST_SRC)
    new, sp, inner = (
        P + "impl#[Searcher]new().",
        P + "impl#[Searcher]search_path().",
        P + "impl#[Searcher]search_path().inner().",
    )
    decl, impl_m, helper = (
        P + "Sink#matched().",
        P + "impl#[Searcher][Sink]matched().",
        P + "helper().",
    )
    for sym, name, hint, span in [
        (P + "Searcher#", "Searcher", "pub struct Searcher;", (1, 1)),
        (new, "new", "pub fn new", (4, 7)),
        (sp, "search_path", "pub fn search_path", (9, 13)),
        (inner, "inner", "fn inner", (10, 10)),
        (P + "Sink#", "Sink", "pub trait Sink", (16, 18)),
        (decl, "matched", "{ helper() > 0 }", (17, 17)),
        (impl_m, "matched", "self.search_path() > 0", (21, 21)),
        (P + "impl#[Searcher][`From<u8>`]from().", "from", "fn from(_: u8)", (25, 25)),
        (
            P + "impl#[Searcher][`From<u16>`]from().",
            "from",
            "fn from(_: u16)",
            (29, 29),
        ),
        (helper, "helper", "pub fn helper", (32, 32)),
        (P + "X.", "X", "static X", (34, 34)),
        (P + "Y.", "Y", "static Y", (35, 35)),
        (P + "tests/", "tests", "mod tests", (37, 43)),
        (P + "tests/t().", "t", "fn t()", (41, 42)),
        (P + "made().", "made", "gen!(made)", (48, 48)),
    ]:
        b.define(f, sym, name, hint, span)
    for sym, name, hint in [
        (helper, "helper", "        helper();"),
        (helper, "helper", "fn inner()"),
        (helper, "helper", "let f = |x: u32| helper()"),
        (inner, "inner", "inner() + f(1)"),
        (helper, "helper", "{ helper() > 0 }"),
        (sp, "search_path", "self.search_path() > 0"),
        (new, "new", "Searcher::new() }"),
        (helper, "helper", "static X"),  # a function reference, not a call
        (helper, "helper", "static Y"),  # a call in a static initialiser
        (new, "new", "assert!(Searcher::new()"),
        (impl_m, "matched", "assert!(Searcher::new().matched()"),
    ]:
        b.ref(f, sym, name, hint)
    return b.write("rust-analyzer", "0.0.0 (test)")


@pytest.fixture(scope="module")
def rust_graph(tmp_path_factory):
    root = tmp_path_factory.mktemp("rust")
    return cs.build(_rust_index(root), root, "rust")


def test_rust_defs_are_functions_methods_and_trait_declarations(rust_graph):
    assert {d["id"] for d in rust_graph.defs} == {
        "src/lib.rs::Searcher.new",
        "src/lib.rs::Searcher.search_path",
        "src/lib.rs::Sink.matched",
        "src/lib.rs::Searcher.matched",
        "src/lib.rs::Searcher.from@25",
        "src/lib.rs::Searcher.from@29",
        "src/lib.rs::helper",
        "src/lib.rs::t",
        "src/lib.rs::made",
    }


def test_rust_def_carries_its_span_and_scip_symbol(rust_graph):
    (sp,) = [d for d in rust_graph.defs if d["qual"] == "Searcher.search_path"]
    assert (sp["line"], sp["end_line"], sp["kind"], sp["symbol"]) == (
        9,
        13,
        "method",
        P + "impl#[Searcher]search_path().",
    )


def test_rust_two_impls_defining_one_qual_in_a_file_are_both_dup(rust_graph):
    assert [d["line"] for d in rust_graph.defs if d.get("dup")] == [25, 29]


def test_rust_function_a_macro_generates_is_flagged_generated(rust_graph):
    assert [d["qual"] for d in rust_graph.defs if d.get("generated")] == ["made"]


def test_rust_items_of_a_cfg_test_module_are_test_code(rust_graph):
    assert {d["qual"] for d in rust_graph.defs if d["test"]} == {"t"}


def test_rust_calls_in_nested_fns_and_closures_fold_into_the_function(rust_graph):
    assert {
        ("Searcher.search_path", "helper", 10),
        ("Searcher.search_path", "helper", 11),
    } <= rows(rust_graph)


def test_rust_every_first_party_call_site_has_one_row(rust_graph):
    assert rows(rust_graph) == {
        ("Searcher.new", "helper", 5),
        ("Searcher.search_path", "helper", 10),
        ("Searcher.search_path", "helper", 11),
        ("Sink.matched", "helper", 17),
        ("Searcher.matched", "Searcher.search_path", 21),
        ("Searcher.from", "Searcher.new", 25),
        ("t", "Searcher.new", 42),
        ("t", "Searcher.matched", 42),
    }


def test_rust_static_initialiser_calls_and_nested_fn_callees_are_dropped(rust_graph):
    assert dict(rust_graph.dropped) == {
        "nested_fn_callee": 1,
        "const_or_static_initializer": 1,
    }


def test_rust_function_reference_is_not_a_call(rust_graph):
    assert rust_graph.notes["fn_reference_not_call"] == 1


def test_scip_cli_writes_the_published_key_order(tmp_path):
    _rust_index(tmp_path)
    dest = tmp_path / "out.json"
    assert (
        cs.main(
            [
                "--index",
                str(tmp_path / "index.scip"),
                "--repo",
                str(tmp_path),
                "--fixture",
                "mini",
                "--repo-url",
                "u",
                "--sha",
                "a" * 40,
                "--made-by",
                "m",
                "--out",
                str(dest),
            ]
        )
        == 0
    )
    doc = json.loads(dest.read_text())
    assert list(doc) == [
        "fixture",
        "language",
        "repo_url",
        "sha",
        "oracle",
        "made_by",
        "defs",
        "calls",
        "dropped",
        "stats",
    ]
    assert doc["oracle"].startswith("rust-analyzer scip (rust-analyzer 0.0.0 (test))")


# -- Python (scip-python) -----------------------------------------------------------------------------------------

C = "scip-python python mini 0.1.0 `mini.core`/"
T = "scip-python python mini 0.1.0 `tests.test_core`/"


def test_python_method_qual_is_the_class_dot_name():
    assert cs.qual_of("scip-python python click 8.1.7 `src.click.core`/Context#invoke().") == ("Context.invoke", None)
    assert cs.qual_of(C + "helper().") == ("helper", None)


def test_python_nested_class_quals_join_the_classes():
    assert cs.qual_of(C + "Context#Inner#m().") == ("Context.Inner.m", None)


def test_python_nested_def_and_local_class_fold_into_the_function():
    assert cs.qual_of(C + "Context#invoke().inner().") == (
        "Context.invoke",
        C + "Context#invoke().",
    )
    assert cs.qual_of(C + "outer().Local#m().") == ("outer", C + "outer().")


def test_python_test_code_is_found_by_location():
    rules = cs.RULES["python"]
    assert all(cs.is_test_location(p, rules) for p in ("tests/test_core.py", "src/x/test_util.py", "conftest.py"))
    assert not cs.is_test_location("src/click/testing.py", rules)


PY_CORE = """\
class Context:
    def __init__(self):
        self.x = helper()

    def invoke(self):
        def inner():
            return helper()
        return inner() + self.other()

    def other(self):
        return 1

    class Inner:
        @staticmethod
        def m():
            return helper()


def helper():
    return 1


VALUE = helper()
"""

PY_TEST = """\
from mini.core import Context


def test_invoke():
    assert Context().invoke() == 2
"""


def _python_index(root: Path) -> cs.ScipIndex:
    """scip-python-shaped, without enclosing ranges: the adapter takes the spans from ``ast``."""
    b, core, test = ScipBuilder(root), "mini/core.py", "tests/test_core.py"
    b.add(core, PY_CORE)
    b.add(test, PY_TEST)
    for sym, name, hint in [
        (C + "Context#", "Context", "class Context"),
        (C + "Context#__init__().", "__init__", "def __init__"),
        (C + "Context#invoke().", "invoke", "def invoke"),
        (C + "Context#invoke().inner().", "inner", "def inner"),
        (C + "Context#other().", "other", "def other"),
        (C + "Context#Inner#", "Inner", "class Inner"),
        (C + "Context#Inner#m().", "m", "def m"),
        (C + "helper().", "helper", "def helper"),
        (C + "VALUE.", "VALUE", "VALUE ="),
    ]:
        b.define(core, sym, name, hint)
    b.ref(core, C + "helper().", "helper", "self.x = helper()")
    b.ref(core, C + "helper().", "helper", "            return helper()", nth=0)  # in inner()
    b.ref(core, C + "helper().", "helper", "            return helper()", nth=1)  # in Inner.m()
    b.ref(core, C + "Context#invoke().inner().", "inner", "return inner()")
    b.ref(core, C + "Context#other().", "other", "self.other()")
    b.ref(core, C + "helper().", "helper", "VALUE = helper()")  # module level
    b.define(test, T + "test_invoke().", "test_invoke", "def test_invoke")
    b.ref(test, C + "Context#", "Context", "from mini.core")
    b.ref(test, C + "Context#", "Context", "assert Context()")
    b.ref(test, C + "Context#invoke().", "invoke", "assert Context().invoke()")
    return b.write("scip-python", "0.6.6")


@pytest.fixture(scope="module")
def python_graph(tmp_path_factory):
    root = tmp_path_factory.mktemp("python")
    index = _python_index(root)
    return cs.build(index, root, cs.detect_language(index))


def test_python_language_is_detected_from_the_indexer(python_graph):
    assert python_graph.language == "python"


def test_python_enclosing_ranges_come_from_ast_when_the_index_has_none(python_graph):
    assert python_graph.notes["python_enclosing_ranges_from_ast"] == 9  # 7 defs and 2 classes
    (invoke,) = [d for d in python_graph.defs if d["qual"] == "Context.invoke"]
    assert (invoke["line"], invoke["end_line"]) == (5, 8)


def test_python_defs_are_functions_and_methods(python_graph):
    assert {d["id"] for d in python_graph.defs} == {
        "mini/core.py::Context.__init__",
        "mini/core.py::Context.invoke",
        "mini/core.py::Context.other",
        "mini/core.py::Context.Inner.m",
        "mini/core.py::helper",
        "tests/test_core.py::test_invoke",
    }


def test_python_test_files_hold_test_defs(python_graph):
    assert {d["qual"] for d in python_graph.defs if d["test"]} == {"test_invoke"}


def test_python_every_first_party_call_site_has_one_row(python_graph):
    assert rows(python_graph) == {
        ("Context.__init__", "helper", 3),
        ("Context.invoke", "helper", 7),
        ("Context.invoke", "Context.other", 8),
        ("Context.Inner.m", "helper", 16),
        ("test_invoke", "Context.invoke", 5),
    }


def test_python_module_level_calls_and_nested_def_callees_are_dropped(python_graph):
    assert dict(python_graph.dropped) == {
        "nested_fn_callee": 1,
        "outside_any_definition": 1,
    }


def test_python_instantiating_a_class_is_counted_but_is_no_call_of_init(python_graph):
    # scip-python names the class at `Context()`, not `__init__`: no ("test_invoke", "Context.__init__") row
    assert python_graph.notes["class_construction_not_a_call"] == 1
    assert ("test_invoke", "Context.__init__", 5) not in rows(python_graph)


PY_QUIRKS = """\
import sys
import typing as t


def deco(x):
    return lambda f: f


@t.overload
def fmt(x: int) -> int: ...
@t.overload
def fmt(x: str) -> str: ...
def fmt(x):
    return g(x)


if sys.platform == "win32":
    def raw():
        return g(1)

    def getchar():
        return g(2) + raw()
else:
    def raw():
        return g(3)

    SETUP = g(4)

    def getchar():
        return g(5)


@deco(g(6))
def decorated():
    return 1


class Runner:
    def isolation(self):
        def inner():
            return g(7)

        return inner()


def g(v):
    return v
"""

Q = "scip-python python mini 0.1.0 `mini.quirks`/"


@pytest.fixture(scope="module")
def python_quirks_graph(tmp_path_factory):
    """scip-python 0.6.8's shape: spans from the decorators on; a later ``def`` of a name is a reference to the
    first; a def nested in a method is a method of the class."""
    root = tmp_path_factory.mktemp("python_quirks")
    b, rel = ScipBuilder(root), "mini/quirks.py"
    b.add(rel, PY_QUIRKS)
    for sym, name, hint, span, nth in [
        ("deco().", "deco", "def deco(x)", (5, 6), None),
        ("fmt().", "fmt", "def fmt(x: int)", (9, 10), None),
        ("raw().", "raw", "def raw", (18, 19), 0),
        ("getchar().", "getchar", "def getchar", (21, 22), 0),
        ("decorated().", "decorated", "def decorated", (33, 35), None),
        ("Runner#", "Runner", "class Runner", (38, 43), None),
        ("Runner#isolation().", "isolation", "def isolation", (39, 43), None),
        ("Runner#inner().", "inner", "def inner", (40, 41), None),
        ("g().", "g", "def g(v)", (46, 47), None),
    ]:
        b.define(rel, Q + sym, name, hint, span, nth)
    for sym, name, hint, nth in [
        ("fmt().", "fmt", "def fmt(x: str)", None),
        ("fmt().", "fmt", "def fmt(x):", None),
        ("raw().", "raw", "def raw", 1),
        ("getchar().", "getchar", "def getchar", 1),
        ("raw().", "raw", "+ raw()", None),
        ("deco().", "deco", "@deco(", None),
        ("Runner#inner().", "inner", "return inner()", None),
    ] + [("g().", "g", f"g({arg})", None) for arg in "x1234567"]:
        b.ref(rel, Q + sym, name, hint, nth)
    index = b.write("scip-python", "0.6.8")
    return cs.build(index, root, cs.detect_language(index))


def test_python_every_def_of_a_redefined_function_is_its_own_caller(python_quirks_graph):
    # the implementation after @overload stubs, and each branch's raw/getchar, own their bodies' calls; the Windows
    # getchar's calls stay getchar's (one span joined per function would hand them to raw, the smaller join)
    assert rows(python_quirks_graph) == {
        ("fmt", "g", 14),
        ("raw", "g", 19),
        ("getchar", "g", 22),
        ("getchar", "raw", 22),
        ("raw", "g", 25),
        ("getchar", "g", 30),
        ("Runner.isolation", "g", 41),
    }
    assert python_quirks_graph.notes["python_redefinitions_made_definitions"] == 4
    assert python_quirks_graph.notes["function_symbol_defined_more_than_once"] == 3


def test_python_a_redefined_function_spans_its_first_to_its_last_def(python_quirks_graph):
    spans = {d["qual"]: (d["line"], d["end_line"]) for d in python_quirks_graph.defs}
    assert spans == {
        "deco": (5, 6),
        "fmt": (10, 14),
        "raw": (18, 25),
        "getchar": (21, 30),
        "decorated": (34, 35),
        "Runner.isolation": (39, 43),
        "g": (46, 47),
    }


def test_python_module_code_between_definitions_and_in_decorators_is_no_functions(python_quirks_graph):
    # SETUP = g(4) lies between the else branch's raw and getchar; @deco(g(6)) runs at module level
    assert dict(python_quirks_graph.dropped) == {"outside_any_definition": 3, "nested_fn_callee": 1}
    assert python_quirks_graph.notes["python_decorators_cut_from_spans"] == 2


def test_python_a_def_nested_in_a_method_folds_into_the_method(python_quirks_graph):
    # scip-python names it Runner#inner(), a method of the class; it is isolation's, as a nested def of a function is
    assert python_quirks_graph.notes["python_nested_functions_rescoped"] == 1
    assert "Runner.inner" not in {d["qual"] for d in python_quirks_graph.defs}


# -- Java (scip-java) ---------------------------------------------------------------------------------------------

J = "scip-java maven . . mini/"

JAVA_SRC = """\
package mini;

public class Box<T> {
    private final T value;
    static final Object EMPTY = new Box<>("");
    static { Helper.touch(); }

    public Box(T value) {
        this.value = value;
        Helper.touch();
    }

    public Box() {
        this(null);
    }

    public T get() { return Helper.wrap(value); }

    public T get(T fallback) {
        return value == null ? fallback : get();
    }

    public Runnable task() {
        return new Runnable() {
            public void run() { Helper.touch(); }
        };
    }
}

class Helper {
    static void touch() {}
    static <T> T wrap(T x) { return x; }
}

class Child extends Box<Integer> {
    Child() { super(1); }
    static Object make() { return new Plain(); }
}

class Plain {}
"""


def test_java_constructor_qual_is_the_class_name_twice():
    assert cs.qual_of(J + "Box#`<init>`(+1).") == ("Box.Box", None)
    assert cs.qual_of(J + "Outer#Inner#`<init>`().") == ("Outer.Inner.Inner", None)


def _java_index(root: Path) -> cs.ScipIndex:
    """scip-java-shaped: enclosing ranges everywhere but on the implicit constructor, which is defined at the class
    name; the anonymous class's method is a local symbol."""
    b, f = ScipBuilder(root), "src/main/java/mini/Box.java"
    b.add(f, JAVA_SRC)
    box_t, box_0 = J + "Box#`<init>`().", J + "Box#`<init>`(+1)."
    touch, wrap, get0 = J + "Helper#touch().", J + "Helper#wrap().", J + "Box#get()."
    for sym, name, hint, span in [
        (J + "Box#", "Box", "public class Box", (3, 28)),
        (J + "Box#EMPTY.", "EMPTY", "Object EMPTY", (5, 5)),
        (box_t, "Box", "public Box(T value)", (8, 11)),
        (box_0, "Box", "public Box()", (13, 15)),
        (get0, "get", "public T get()", (17, 17)),
        (J + "Box#get(+1).", "get", "public T get(T fallback)", (19, 21)),
        (J + "Box#task().", "task", "public Runnable task()", (23, 27)),
        (J + "Helper#", "Helper", "class Helper", (30, 33)),
        (touch, "touch", "static void touch()", (31, 31)),
        (wrap, "wrap", "static <T> T wrap", (32, 32)),
        (J + "Child#", "Child", "class Child", (35, 38)),
        (J + "Child#`<init>`().", "Child", "Child() {", (36, 36)),
        (J + "Child#make().", "make", "static Object make()", (37, 37)),
        (J + "Plain#", "Plain", "class Plain {}", (40, 40)),
        (J + "Plain#`<init>`().", "Plain", "class Plain {}", None),  # implicit: no span, at the class name
        ("local 0", "run", "public void run()", (25, 25)),
    ]:
        b.define(f, sym, name, hint, span)
    for sym, name, hint in [
        (box_t, "Box", 'new Box<>("")'),
        (touch, "touch", "static { Helper.touch(); }"),
        (touch, "touch", "        Helper.touch();"),
        (box_t, "this", "this(null)"),
        (wrap, "wrap", "Helper.wrap(value)"),
        (get0, "get", "fallback : get()"),
        (touch, "touch", "public void run() { Helper.touch(); }"),
        (box_t, "super", "super(1)"),
        (J + "Plain#`<init>`().", "Plain", "return new Plain()"),
    ]:
        b.ref(f, sym, name, hint)
    return b.write("scip-java", "0.14.2")


@pytest.fixture(scope="module")
def java_graph(tmp_path_factory):
    root = tmp_path_factory.mktemp("java")
    index = _java_index(root)
    return cs.build(index, root, cs.detect_language(index))


def test_java_overloads_stay_distinct_defs_with_the_line_in_the_id(java_graph):
    assert sorted(d["id"] for d in java_graph.defs if d.get("dup")) == [
        "src/main/java/mini/Box.java::Box.Box@13",
        "src/main/java/mini/Box.java::Box.Box@8",
        "src/main/java/mini/Box.java::Box.get@17",
        "src/main/java/mini/Box.java::Box.get@19",
    ]


def test_java_implicit_default_constructor_is_no_def(java_graph):
    assert "Plain.Plain" not in {d["qual"] for d in java_graph.defs}
    assert java_graph.notes["implicit_constructors_not_defs"] == 1


def test_java_new_super_and_this_are_calls_of_the_constructor_the_index_names(java_graph):
    assert rows(java_graph) == {
        ("Box.Box", "Helper.touch", 10),
        ("Box.Box", "Box.Box", 14),  # this(null)
        ("Box.get", "Helper.wrap", 17),
        ("Box.get", "Box.get", 20),
        ("Box.task", "Helper.touch", 25),  # in the anonymous class: folds into the method that creates it
        ("Child.Child", "Box.Box", 36),  # super(1)
    }


def test_java_initialisers_and_implicit_constructor_calls_are_dropped(java_graph):
    # `new Box<>("")` is a call only because type arguments may sit before the `(`
    assert dict(java_graph.dropped) == {
        "field_initializer": 1,
        "initializer_block": 1,
        "implicit_constructor_callee": 1,
    }


def test_java_definitions_are_never_flagged_generated(java_graph):
    assert not any(d.get("generated") for d in java_graph.defs)


def test_check_tasks_backs_a_constructor_callee_only_by_new_super_or_this_calls(tmp_path):
    """A `Foo.Foo` callee is shown by `new Foo<>(`, `super(` or `this(`; the word `this` in `this.x = 1` calls
    nothing, so that line backs no constructor row."""
    from eval.agent_ab import check_tasks

    (tmp_path / "Foo.java").write_text(
        "class Foo {\n"
        "    int x;\n"
        "    Foo() {\n"
        "        this.x = 1;\n"
        "    }\n"
        "    Foo(int y) {\n"
        "        this ();\n"
        "    }\n"
        "    static Foo make() {\n"
        "        return new Foo<>();\n"
        "    }\n"
        "}\n"
    )

    def task(*evidence: str) -> dict:
        return {
            "id": "t",
            "class": "impact",
            "question": "If Foo() changed?",
            "truth": {"items": ["Foo.java:Foo.make"], "evidence": list(evidence)},
        }

    assert check_tasks.check(task("Foo.java:10 return new Foo<>(); (Foo.make -> Foo.Foo)"), tmp_path) == ([], [])
    chained = task("Foo.java:10 return new Foo<>(); (Foo.make -> Foo.Foo)", "Foo.java:7 this (); (Foo.Foo -> Foo.Foo)")
    assert check_tasks.check(chained, tmp_path) == ([], [])
    field = task("Foo.java:10 return new Foo<>(); (Foo.make -> Foo.Foo)", "Foo.java:4 this.x = 1; (Foo.Foo -> Foo.Foo)")
    assert check_tasks.check(field, tmp_path)[0] == ["callee 'Foo' is not on Foo.java:4: 'this.x = 1;'"]
    ts_field = task("Foo.java:10 return new Foo<>(); (Foo.make -> Foo.Foo)", "Foo.java:4 this.x = 1; (Foo.Foo -> Bar.constructor)")
    assert check_tasks.check(ts_field, tmp_path)[0] == ["callee 'constructor' is not on Foo.java:4: 'this.x = 1;'"]


# -- TypeScript (scip-typescript) ---------------------------------------------------------------------------------

TS = "scip-typescript npm mini 1.0.0 src/`parser.ts`/"
TT = "scip-typescript npm mini 1.0.0 src/__tests__/`parser-test.ts`/"

TS_SRC = """\
export class Parser {
  private lexer: Lexer;

  constructor(source: string) {
    this.lexer = new Lexer(source);
  }

  parse(): unknown {
    return this.parseOne(helper(1));
  }

  parseOne(x: number): unknown;
  parseOne(x: string): unknown;
  parseOne(x: any): unknown {
    return build(x);
  }
}

export class Lexer {
  constructor(public source: string) {}
}

export class Plain {}

export function helper(n: number): number {
  return n;
}

export const build = (x: unknown): string => {
  return wrap`${x}`;
};

export function wrap(parts: TemplateStringsArray, ...xs: unknown[]): string {
  return parts.join("");
}

export const DEFAULT = helper(0);

function make(): Plain {
  return new Plain();
}

export function fresh(): Parser {
  return new Parser("");
}
"""

TS_TEST = """\
import { fresh } from "../parser";

export function runParser() {
  return fresh().parse();
}
"""


def test_typescript_constructor_and_accessor_quals_read_as_declared():
    assert cs.qual_of(TS + "Parser#`<constructor>`().") == ("Parser.constructor", None)
    assert cs.qual_of(TS + "Parser#`<get>size`().") == ("Parser.size", None)


def test_typescript_test_code_is_found_by_location():
    rules = cs.RULES["typescript"]
    tests = ("src/__tests__/parser-test.ts", "src/__testUtils__/dedent.ts", "test/en.test.ts", "src/types.d.ts")
    assert all(cs.is_test_location(p, rules) for p in tests)
    assert not cs.is_test_location("src/testing/parser.ts", rules)


def test_typescript_calls_may_carry_type_arguments_optional_chaining_or_a_template():
    after = cs.RULES["typescript"].call_after
    assert all(after.match(s) for s in ("<T>(x)", "?.(x)", "`a${b}`", " (x)"))
    assert not any(after.match(s) for s in (" < limit && y", ".call(x)", ";"))


def _ts_index(root: Path) -> cs.ScipIndex:
    """Shaped like scip-typescript's output (0.4.0 to 0.6.2): `new Lexer(` names Lexer's declared constructor, `new
    Plain()` (no constructor) the class; the function-valued `build` and the plain `DEFAULT` are terms, and only `build`
    has an enclosing range; the overloads of parseOne are three definitions of one symbol."""
    b, f, t = ScipBuilder(root), "src/parser.ts", "src/__tests__/parser-test.ts"
    b.add(f, TS_SRC)
    b.add(t, TS_TEST)
    ctor, lexer_ctor, parse_one = TS + "Parser#`<constructor>`().", TS + "Lexer#`<constructor>`().", TS + "Parser#parseOne()."
    helper, build, wrap, fresh = TS + "helper().", TS + "build.", TS + "wrap().", TS + "fresh()."
    for sym, name, hint, span in [
        (TS + "Parser#", "Parser", "export class Parser", (1, 17)),
        (TS + "Parser#lexer.", "lexer", "private lexer", None),
        (ctor, "constructor", "constructor(source: string)", (4, 6)),
        (TS + "Parser#parse().", "parse", "parse(): unknown", (8, 10)),
        (parse_one, "parseOne", "parseOne(x: number)", (12, 12)),
        (parse_one, "parseOne", "parseOne(x: string)", (13, 13)),
        (parse_one, "parseOne", "parseOne(x: any)", (14, 16)),
        (TS + "Lexer#", "Lexer", "export class Lexer", (19, 21)),
        (lexer_ctor, "constructor", "constructor(public source", (20, 20)),
        (TS + "Plain#", "Plain", "export class Plain", (23, 23)),
        (helper, "helper", "export function helper", (25, 27)),
        (build, "build", "export const build", (29, 31)),
        (wrap, "wrap", "export function wrap", (33, 35)),
        (TS + "DEFAULT.", "DEFAULT", "export const DEFAULT", None),
        (TS + "make().", "make", "function make()", (39, 41)),
        (fresh, "fresh", "export function fresh", (43, 45)),
    ]:
        b.define(f, sym, name, hint, span)
    for sym, name, hint in [
        (lexer_ctor, "Lexer", "new Lexer(source)"),
        (parse_one, "parseOne", "this.parseOne(helper(1))"),
        (helper, "helper", "helper(1)"),
        (build, "build", "return build(x)"),
        (wrap, "wrap", "wrap`${x}`"),
        (helper, "helper", "helper(0)"),
        (TS + "Plain#", "Plain", "new Plain()"),
        (ctor, "Parser", 'new Parser("")'),
    ]:
        b.ref(f, sym, name, hint)
    b.define(t, TT + "runParser().", "runParser", "export function runParser", (3, 5))
    b.ref(t, fresh, "fresh", "import { fresh }")
    b.ref(t, fresh, "fresh", "return fresh()")
    b.ref(t, TS + "Parser#parse().", "parse", "fresh().parse()")
    return b.write("scip-typescript", "0.6.2")


@pytest.fixture(scope="module")
def ts_graph(tmp_path_factory):
    root = tmp_path_factory.mktemp("typescript")
    index = _ts_index(root)
    return cs.build(index, root, cs.detect_language(index))


def test_typescript_defs_include_function_valued_variables_but_not_values(ts_graph):
    assert {d["id"] for d in ts_graph.defs} == {
        "src/parser.ts::Parser.constructor",
        "src/parser.ts::Parser.parse",
        "src/parser.ts::Parser.parseOne",
        "src/parser.ts::Lexer.constructor",
        "src/parser.ts::helper",
        "src/parser.ts::build",
        "src/parser.ts::wrap",
        "src/parser.ts::make",
        "src/parser.ts::fresh",
        "src/__tests__/parser-test.ts::runParser",
    }
    assert ts_graph.notes["typescript_function_valued_variables_promoted"] == 1


def test_typescript_overloads_span_from_the_first_signature_to_the_implementation(ts_graph):
    (parse_one,) = [d for d in ts_graph.defs if d["qual"] == "Parser.parseOne"]
    assert (parse_one["line"], parse_one["end_line"]) == (12, 16)
    assert ts_graph.notes["typescript_overloaded_symbols_merged"] == 1


def test_typescript_every_first_party_call_site_has_one_row(ts_graph):
    assert rows(ts_graph) == {
        ("Parser.constructor", "Lexer.constructor", 5),  # `new` of a class that declares its constructor
        ("Parser.parse", "Parser.parseOne", 9),
        ("Parser.parse", "helper", 9),
        ("Parser.parseOne", "build", 15),  # inside the implementation, not the first signature
        ("build", "wrap", 30),  # a tagged template
        ("fresh", "Parser.constructor", 44),
        ("runParser", "fresh", 4),
        ("runParser", "Parser.parse", 4),
    }


def test_typescript_class_without_constructor_and_module_level_calls_have_no_row(ts_graph):
    assert ts_graph.notes["class_construction_not_a_call"] == 1  # new Plain()
    assert dict(ts_graph.dropped) == {"outside_any_definition": 1}  # DEFAULT = helper(0)


def test_typescript_test_dirs_hold_test_defs(ts_graph):
    assert {d["qual"] for d in ts_graph.defs if d["test"]} == {"runParser"}
