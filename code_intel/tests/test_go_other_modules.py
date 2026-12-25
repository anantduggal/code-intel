"""A value whose type stands in another module: the type is read where Go itself has that module, so a call on it links."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import LINKS, GraphStore
from code_intel.tests.differential import Repo
from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.languages.engine import Grammar

# A table that hands back what the project put in, in each of the ways the language has for it.
TABLE = """
    package table

    type Table[V any] struct { root node[V]; Last V }
    type node[V any] struct { value V }

    func New[V any](first V) *Table[V] { return &Table[V]{} }
    func (t *Table[V]) Get(key string) (V, bool) { return t.root.value, true }
    func (t *Table[V]) All() func(yield func(string, V) bool) { return nil }
    """
ROW = """
    package shop

    type Row struct{}
    type Other struct{}

    func (r *Row) add()   {}
    func (r *Other) add() {}
    """


@pytest.fixture
def downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty download folder of Go, named as `go env -w` or the shell would."""
    folder = tmp_path / "downloads"
    folder.mkdir()
    monkeypatch.setenv("GOMODCACHE", str(folder))
    return folder


def put(folder: Path, files: dict[str, str]) -> None:
    for path, source in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(textwrap.dedent(source).lstrip())


def shop(tmp_path: Path, use: str, needs: str = "require example.com/table v1.2.0", **files: str) -> RecordingGraph:
    root = tmp_path / "shop"
    root.mkdir()
    return link_module(root, {"row.go": ROW, "use.go": use, **files}, needs=needs)


USES = {
    "result": 'func use(t *table.Table[*Row]) { r, _ := t.Get("a"); r.add() }',
    "loop": "func use(t *table.Table[*Row]) { for _, r := range t.All() { r.add() } }",
    "field": "func use(t *table.Table[*Row]) { t.Last.add() }",
    "constructor": "func use() { t := table.New(&Row{}); t.Last.add() }",
    "embedded": 'type rows struct{ *table.Table[*Row] }\nfunc use(t rows) { r, _ := t.Get("a"); r.add() }',
}


@pytest.mark.parametrize("use", USES.values(), ids=USES)
def test_a_value_from_another_module_has_its_type(tmp_path: Path, downloads: Path, use: str) -> None:
    put(downloads, {"example.com/table@v1.2.0/table.go": TABLE})
    graph = shop(tmp_path, f'package shop\nimport "example.com/table"\n{use}\n')
    assert graph.calls("use.go:use") == ["row.go:Row.add"]
    assert graph.calls("use.go:use", certain=False) == []


def test_the_fields_of_a_result_that_is_written_out_are_known(tmp_path: Path, downloads: Path) -> None:
    """The braces of `[]struct {` hold fields; those of the function come after them."""
    rows = """
        package table
        type Table[V any] struct { Last V }
        func Rows[V any](t *Table[V]) []struct {
            Key   string
            Value V
        } {
            return nil
        }
        """
    put(downloads, {"example.com/table@v1.2.0/table.go": rows})
    use = "func use(t *table.Table[*Row]) { for _, r := range table.Rows(t) { r.Value.add() } }"
    assert shop(tmp_path, f'package shop\nimport "example.com/table"\n{use}\n').calls("use.go:use") == ["row.go:Row.add"]


def test_a_file_is_parsed_once_where_another_one_names_a_type_as_go_does(
    tmp_path: Path, downloads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside = {"any.go": "package table\ntype any interface{}\n", "c.go": "package table\nfunc C() {}\n"}
    put(downloads, {f"example.com/table@v1.2.0/{name}": text for name, text in {"table.go": TABLE, **beside}.items()})
    parsed: list[bytes] = []
    parse = Grammar.parse
    monkeypatch.setattr(Grammar, "parse", lambda grammar, source: parsed.append(source) or parse(grammar, source))
    graph = shop(tmp_path, f'package shop\nimport "example.com/table"\n{USES["result"]}\n')
    assert graph.calls("use.go:use") == ["row.go:Row.add"]
    assert len([source for source in parsed if b"func C()" in source]) == 1


def test_nothing_of_the_module_enters_the_graph(tmp_path: Path, downloads: Path) -> None:
    put(downloads, {"example.com/table@v1.2.0/table.go": TABLE})
    graph = shop(tmp_path, f'package shop\nimport "example.com/table"\n{USES["result"]}\n')
    held = [
        n for n in graph.iter_nodes() if "table" in f"{n.id} {n.file_path} {n.source}" and not n.id.startswith(("use.go", "<external>"))
    ]
    assert held == []
    assert str(downloads) not in "".join(f"{n.id}{n.file_path}{n.metadata}" for n in graph.iter_nodes())


# Go's own rules for where a module lies: go.mod reference, "Module cache", "replace directive", "Vendoring".
PLACES = {
    "the version that go.mod names": ("require example.com/table v1.2.0", "downloads/example.com/table@v1.2.0", True),
    "another version": ("require example.com/table v1.2.0", "downloads/example.com/table@v1.3.0", False),
    "a module that go.mod does not name": ("", "downloads/example.com/table@v1.2.0", False),
    "in a block, with a comment": ("require (\n\texample.com/table v1.2.0 // indirect\n)", "downloads/example.com/table@v1.2.0", True),
    "replaced by another module": (
        "require example.com/table v1.2.0\nreplace example.com/table => example.com/Fork/table v0.1.0",
        "downloads/example.com/!fork/table@v0.1.0",
        True,
    ),
    "another version replaced": (
        "require example.com/table v1.2.0\nreplace example.com/table v1.1.0 => example.com/fork v0.1.0",
        "downloads/example.com/table@v1.2.0",
        True,
    ),
    "replaced by a folder outside the project": (
        "require example.com/table v1.2.0\nreplace example.com/table => ../beside",
        "beside",
        False,
    ),
    "vendored": ("require example.com/table v1.2.0", "shop/vendor/example.com/table", True),
    "in vendor, but not in its list": ("require example.com/table v1.2.0", "shop/vendor/example.com/unlisted", False),
}


@pytest.mark.parametrize(("needs", "place", "found"), PLACES.values(), ids=PLACES)
def test_a_module_is_read_where_go_has_it(tmp_path: Path, downloads: Path, needs: str, place: str, found: bool) -> None:
    files = {f"{place}/table.go": TABLE}
    root = tmp_path / "shop"
    root.mkdir()
    if "vendor" in place:
        files["shop/vendor/modules.txt"] = "# example.com/table v1.2.0\n## explicit\nexample.com/table\n"
    put(tmp_path, files)
    package = place.rpartition("vendor/")[2] if "vendor" in place else "example.com/table"
    use = f'package shop\nimport "{package}"\n{USES["result"]}\n'
    graph = link_module(root, {"row.go": ROW, "use.go": use}, needs=needs)
    assert graph.calls("use.go:use") == (["row.go:Row.add"] if found else [])


def test_the_package_clause_names_an_import(tmp_path: Path, downloads: Path) -> None:
    """`import "example.com/go-rows/v3/lib"` binds the name that the package itself has, here `table`."""
    put(downloads, {"example.com/go-rows/v3@v3.0.1/lib/a.go": TABLE})
    graph = shop(
        tmp_path, f'package shop\nimport "example.com/go-rows/v3/lib"\n{USES["result"]}\n', "require example.com/go-rows/v3 v3.0.1"
    )
    assert graph.calls("use.go:use") == ["row.go:Row.add"]


def test_a_type_can_come_through_a_second_module(tmp_path: Path, downloads: Path) -> None:
    put(
        downloads,
        {
            "example.com/table@v1.2.0/table.go": TABLE,
            "example.com/store@v0.1.0/store.go": 'package store\nimport "example.com/table"\ntype Store[V any] struct{ table.Table[V] }\n',
        },
    )
    use = 'package shop\nimport "example.com/store"\nfunc use(s *store.Store[*Row]) { r, _ := s.Get("a"); r.add() }\n'
    needs = "require (\n\texample.com/store v0.1.0\n\texample.com/table v1.2.0 // indirect\n)"
    assert shop(tmp_path, use, needs).calls("use.go:use") == ["row.go:Row.add"]


def test_a_method_can_come_from_a_type_that_a_vendored_one_embeds(tmp_path: Path, downloads: Path) -> None:
    """Asking for `Store` leads to `Table`, in another package, and that to `node`, in another file of it."""
    head, node = textwrap.dedent(TABLE).lstrip().split("type node[V any]")
    vendored = {
        "modules.txt": "# example.com/store v0.1.0\n## explicit\nexample.com/store\nexample.com/store/table\n",
        "example.com/store/store.go": 'package store\nimport tables "example.com/store/table"\ntype Shop[V any] = Store[V]\ntype Store[V any] struct{ *tables.Table[V] }\n',
        "example.com/store/table/table.go": head,
        "example.com/store/table/node.go": f"package table\n\ntype node[V any]{node}",
    }
    (tmp_path / "shop").mkdir()
    put(tmp_path, {f"shop/vendor/{path}": text for path, text in vendored.items()})
    use = 'package shop\nimport "example.com/store"\nfunc use(s store.Shop[*Row]) { r, _ := s.Get("a"); r.add() }\n'
    graph = link_module(tmp_path / "shop", {"row.go": ROW, "use.go": use}, needs="require example.com/store v0.1.0")
    assert graph.calls("use.go:use") == ["row.go:Row.add"]


def test_a_link_out_of_the_module_is_not_followed(tmp_path: Path, downloads: Path) -> None:
    put(tmp_path, {"private/table.go": TABLE})
    (downloads / "example.com/table@v1.2.0").mkdir(parents=True)
    (downloads / "example.com/table@v1.2.0/table.go").symlink_to(tmp_path / "private/table.go")
    graph = shop(tmp_path, f'package shop\nimport "example.com/table"\n{USES["result"]}\n')
    assert graph.calls("use.go:use") == []


def test_a_module_folder_that_is_a_link_out_is_not_read(tmp_path: Path, downloads: Path) -> None:
    put(tmp_path, {"private/table.go": TABLE})
    (downloads / "example.com").mkdir()
    (downloads / "example.com/table@v1.2.0").symlink_to(tmp_path / "private")
    graph = shop(tmp_path, f'package shop\nimport "example.com/table"\n{USES["result"]}\n')
    assert graph.calls("use.go:use") == []


@pytest.mark.parametrize("name", ["LICENSE", "broken.go"])
@pytest.mark.parametrize("place", ["shop/vendor/example.com/table", "downloads/example.com/table@v1.2.0"], ids=["vendored", "downloaded"])
def test_a_file_that_cannot_be_read_stops_no_build(tmp_path: Path, downloads: Path, place: str, name: str) -> None:
    (tmp_path / "shop").mkdir()
    put(tmp_path, {f"{place}/table.go": TABLE, f"{place}/{name}": "package table\n"})
    if "vendor" in place:
        put(tmp_path, {"shop/vendor/modules.txt": "example.com/table\n"})
    (tmp_path / place / name).chmod(0)
    use = f'package shop\nimport "example.com/table"\n{USES["result"]}\n'
    graph = link_module(tmp_path / "shop", {"row.go": ROW, "use.go": use}, needs="require example.com/table v1.2.0")
    assert graph.calls("use.go:use") == ["row.go:Row.add"]


def test_a_name_in_go_mod_cannot_leave_the_download_folder(tmp_path: Path, downloads: Path) -> None:
    put(tmp_path, {"private@v1.2.0/table.go": TABLE})
    graph = shop(tmp_path, f'package shop\nimport "../private"\n{USES["result"]}\n', "require ../private v1.2.0")
    assert graph.calls("use.go:use") == []


@pytest.mark.parametrize("where", ["downloaded", "vendored"])
def test_an_update_sees_a_module_that_came_or_changed(tmp_path: Path, downloads: Path, where: str) -> None:
    repo, db = Repo(tmp_path / "shop"), tmp_path / "state" / "graph.db"
    files = {
        "go.mod": "module shop\nrequire example.com/table v1.2.0\n",
        "row.go": textwrap.dedent(ROW),
        "use.go": f'package shop\nimport "example.com/table"\n{USES["result"]}\n',
    }
    if where == "vendored":
        files["vendor/modules.txt"] = "# example.com/table v1.2.0\n## explicit\nexample.com/table\n"
        files["vendor/example.com/table/table.go"] = "package table\n"
    for path, source in files.items():
        repo.write(path, source)
    repo.commit("a shop")

    def callers(*how: str) -> tuple[list[str], str]:
        said = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *how])
        assert said.exit_code == 0, said.output
        with GraphStore(db) as graph:
            graph.init_db(read_only=True)
            rows = graph.query(f"SELECT a.id FROM {LINKS} WHERE r.type = 'CALLS' AND b.name = 'add'")
        return [row[0] for row in rows], said.output

    assert callers()[0] == []
    if where == "vendored":
        repo.write("vendor/example.com/table/table.go", textwrap.dedent(TABLE))
        repo.commit("the vendored module is another")
    else:
        put(downloads, {"example.com/table@v1.2.0/table.go": TABLE})
    assert callers("--incremental")[0] == ["use.go:use:Function"]
    assert "Nothing changed since the last build" in callers("--incremental")[1]


ASSIGNED = {
    "assigned": ("row := t.Find()\n\tif row == nil {\n\t\trow = fresh()\n\t}\n\trow.add()", ["row.go:Row.add"]),
    "with another name": ("row, _ := t.Both()\n\trow, n := fresh(), 1\n\t_ = n\n\trow.add()", ["row.go:Row.add"]),
    "two types": ("row := t.Find()\n\trow = fresh()\n\trow = &Other{}\n\trow.add()", ["row.go:Row.add", "row.go:Other.add"]),
    "after the call": ("row := t.Find()\n\trow.add()\n\trow = fresh()", []),
    "nil": ("row := t.Find()\n\trow = nil\n\trow.add()", []),
    "another variable of the name": ("row := t.Find()\n\t{\n\t\trow := fresh()\n\t\t_ = row\n\t}\n\trow.add()", []),
}


@pytest.mark.parametrize(("body", "runs"), ASSIGNED.values(), ids=ASSIGNED)
def test_what_is_assigned_to_a_variable_says_what_it_may_be(tmp_path: Path, downloads: Path, body: str, runs: list[str]) -> None:
    """The module is not on this machine, so `t.Find()` has no type. A value that is assigned to a variable has its type, or one
    that fits its interface (Go spec, "Assignability"): what is called on it may be that type's method."""
    use = f'package shop\nimport "example.com/table"\nfunc fresh() *Row {{ return nil }}\nfunc use(t *table.Table) {{\n\t{body}\n}}\n'
    graph = shop(tmp_path, use)
    assert [c for c in graph.calls("use.go:use") if c.endswith(".add")] == []
    assert graph.calls("use.go:use", certain=False) == runs
