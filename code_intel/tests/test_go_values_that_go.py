"""A Go package has a constant or a variable no more: whoever still uses it is told, by ``code-intel diff-impact`` and by
``code-intel review --no-model``."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

import pytest

from code_intel.review.engine import review
from code_intel.tests.test_go_names_that_go import _report
from pipeline.languages import go_surface
from pipeline.languages.go_surface import read_package

pytest.importorskip("tree_sitter_go")

LIB = "package lib\n\n// Limit is the most.\nconst Limit = 40\n\nvar Mode = 1\n"
NO_LIMIT, NO_MODE = LIB.replace("// Limit is the most.\nconst Limit = 40\n\n", ""), LIB.replace("\nvar Mode = 1\n", "")
IMPORT = 'package main\n\nimport "tiny/c%/lib"\n\n'
#: Each has a folder of its own, ``%`` is its number: the files before, and those that the change writes anew (None: the file goes). The
#: compiler of Go (1.27) refuses each line that has ``// !`` at its end, and takes the rest
CASES: dict[str, tuple[dict[str, str], dict[str, str | None]]] = {
    "a constant": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }} // !\n"}, {"lib/a.go": NO_LIMIT}),
    "a variable that is set": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{\n\tlib.Mode = 2 // !\n\t_ = lib.Limit\n}}\n"}, {"lib/a.go": NO_MODE}),
    "one with another name now": ({"lib/a.go": LIB, "main.go": f"{IMPORT}var top = lib.Limit // !\n\nfunc main() {{ _ = top }}\n"}, {"lib/a.go": LIB.replace("Limit = ", "Most = ")}),
    "one of a group": (
        {"lib/a.go": "package lib\n\nconst (\n\tA = iota\n\tB\n\tC\n)\n", "main.go": f"{IMPORT}func main() {{\n\tswitch 1 {{\n\tcase lib.B: // !\n\tcase lib.C:\n\t}}\n}}\n"},
        {"lib/a.go": "package lib\n\nconst (\n\tA = iota\n\tC\n)\n"},
    ),
    "one of two in a line": ({"lib/a.go": "package lib\n\nvar x, Y = 1, 2\n", "main.go": f"{IMPORT}func main() {{ _ = lib.Y }} // !\n"}, {"lib/a.go": "package lib\n\nvar x = 1\n"}),
    "in its own package": ({"lib/a.go": "package lib\n\nvar mode = 1\n", "lib/b.go": "package lib\n\nfunc get() int { return mode } // !\n"}, {"lib/a.go": "package lib\n"}),
    "in the tests of its package": ({"lib/a.go": "package lib\n\nvar mode = 1\n", "lib/b_test.go": "package lib\n\nfunc tested() int { return mode } // !\n"}, {"lib/a.go": "package lib\n"}),
    "under another name of the package": ({"lib/a.go": LIB, "main.go": 'package main\n\nimport own "tiny/c%/lib"\n\nfunc main() { _ = own.Limit } // !\n'}, {"lib/a.go": NO_LIMIT}),
    "without the name of the package": ({"lib/a.go": LIB, "main.go": 'package main\n\nimport . "tiny/c%/lib"\n\nfunc main() { _ = Limit + Mode } // !\n'}, {"lib/a.go": NO_LIMIT}),
    "one that a call makes": (
        {"lib/a.go": 'package lib\n\nimport "errors"\n\nvar Stay = errors.New("s")\n\nvar ErrGone = errors.New("x")\n', "main.go": f"{IMPORT}func main() {{ _ = lib.ErrGone }} // !\n"},
        {"lib/a.go": 'package lib\n\nimport "errors"\n\nvar Stay = errors.New("s")\n'},
    ),
    "one that holds a function, and one of a type with a name": (
        {"lib/a.go": "package lib\n\ntype Conf struct{ N int }\n\nvar Hook = func() {}\n\nvar Default Conf\n", "main.go": f"{IMPORT}func main() {{\n\tlib.Hook() // !\n\t_ = lib.Default.N // !\n}}\n"},
        {"lib/a.go": "package lib\n\ntype Conf struct{ N int }\n"},
    ),
    "a key of a map": (
        {"lib/a.go": "package lib\n\nconst Red = 1\n", "lib/b.go": "package lib\n\ntype Names map[int]string\n\nvar one = Names{Red: \"r\"} // !\n\nvar two = map[string]Names{\"x\": {Red: \"r\"}} // !\n"},
        {"lib/a.go": "package lib\n"},
    ),
    "one that is a type now": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit + 1 }} // !\n"}, {"lib/a.go": LIB.replace("const Limit = 40", "type Limit int")}),
    "one that is a type now, and a value is asked for": (
        {"lib/a.go": LIB, "main.go": f"{IMPORT}func set(n int) {{}}\n\nfunc main() {{ set(lib.Limit) }} // !\n"},
        {"lib/a.go": LIB.replace("const Limit = 40", "type Limit int"), "main.go": f"{IMPORT}func set(n lib.Limit) {{}}\n\nfunc main() {{ set(lib.Limit) }} // !\n"},
    ),
    "two of one line, each with a user of its own": (
        {"lib/a.go": "package lib\n\nconst A, B = 1, 2\n", "one.go": f"{IMPORT}func one() int {{ return lib.A }} // !\n", "two.go": f"{IMPORT}func main() {{ _ = lib.B }} // !\n"},
        {"lib/a.go": "package lib\n"},
    ),
    "a key of a map whose values have a type of the function's own, or a length with a name": (
        {
            "lib/a.go": "package lib\n\nconst Key = 1\n",
            "lib/b.go": "package lib\n\nconst n = 4\n\nvar sums = map[int][n]byte{Key: {}} // !\n\nvar grid = [n][n]int{0: {Key: 1}} // !\n\nfunc held[T any](v T) any {\n\ttype row struct{ Key int }\n\t_ = map[int]T{Key: v} // !\n\treturn map[int]row{Key: {Key: 1}} // !\n}\n",
        },
        {"lib/a.go": "package lib\n"},
    ),
    "a dot import of a package with a small name like it": (
        {"lib/a.go": "package lib\n\nconst limit = 4\n", "cfg/a.go": "package cfg\n\nconst limit = 9\n\nvar Other = limit\n", "lib/b.go": 'package lib\n\nimport . "tiny/c%/cfg"\n\nfunc get() int { return limit + Other } // !\n'},
        {"lib/a.go": "package lib\n"},
    ),
    "its file goes": ({"lib/a.go": LIB, "lib/b.go": "package lib\n\nvar Other = 1\n", "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }} // !\n"}, {"lib/a.go": None}),
    **{
        f"its file is {name} now, which Go does not read": (
            {"lib/a.go": f"{LIB}// {name}\n", "lib/b.go": "package lib\n\nvar Other = 1\n", "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }} // !\n", "lib/_old.go": "package lib\n\nvar old = Limit\n"},
            {"lib/a.go": None, f"lib/{name}": f"{LIB}// {name}\n"},  # git sees each go to its own new name
        )
        for name in ("_a.go", ".a.go", "a.go.disabled")
    },
    "it moves to another package": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }} // !\n"}, {"lib/a.go": NO_LIMIT, "new/a.go": "package new\n\nconst Limit = 40\n"}),
    # nothing of these breaks
    "it moves to another file": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }}\n"}, {"lib/a.go": NO_LIMIT, "lib/b.go": "package lib\n\nconst Limit = 40\n"}),
    "its user takes it from there": (
        {"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }}\n"},
        {"lib/a.go": NO_LIMIT, "new/a.go": "package new\n\nconst Limit = 40\n", "main.go": 'package main\n\nimport "tiny/c%/new"\n\nfunc main() { _ = new.Limit }\n'},
    ),
    "a variable that is a constant now": ({"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Mode }}\n"}, {"lib/a.go": LIB.replace("var Mode", "const Mode")}),
    "one that is a type now, and its user takes the type": (
        {"lib/a.go": LIB, "main.go": f"{IMPORT}func main() {{ _ = lib.Limit }}\n"},
        {
            "lib/a.go": LIB.replace("const Limit = 40", "type Limit int\n\nfunc (l *Limit) Set() {}\n\nfunc (l Limit) Get() int { return 1 }"),
            "main.go": f"{IMPORT}type conf struct{{ n lib.Limit }}\n\nvar _ interface{{ Set() }} = (*lib.Limit)(nil)\n\nfunc main() {{\n\tvar m lib.Limit\n\t_, _, _ = []lib.Limit{{m}}, conf{{n: 2}}, lib.Limit.Get\n}}\n",
        },
    ),
    "it moves from one dot import to another": (
        {"lib/a.go": LIB, "cfg/a.go": "package cfg\n\nconst Other = 1\n", "main.go": 'package main\n\nimport (\n\t. "tiny/c%/cfg"\n\t. "tiny/c%/lib"\n)\n\nfunc main() { _ = Limit + Mode + Other }\n'},
        {"lib/a.go": NO_LIMIT, "cfg/a.go": "package cfg\n\nconst Other = 1\n\nconst Limit = 40\n"},
    ),
    "a name of the user's own": (
        {
            "lib/a.go": LIB,
            "main.go": f"{IMPORT}type box struct{{ Limit int }}\n\nfunc (b box) Mode() int {{ return b.Limit }}\n\nfunc main() {{\n\tLimit := lib.Mode\n\tb := box{{Limit: Limit}}\n\t_ = b.Limit + b.Mode()\n}}\n",
        },
        {"lib/a.go": NO_LIMIT},
    ),
    "a parameter without a body": (
        {"lib/a.go": "package lib\n\nconst limit = 1\n", "lib/b.go": "package lib\n\ntype Store interface{ List(limit int) }\n\ntype Get func(limit int)\n"},
        {"lib/a.go": "package lib\n"},
    ),
    "a field of a type with a name, in a list": (
        {"lib/a.go": "package lib\n\nconst Red = 1\n", "lib/b.go": "package lib\n\ntype row struct{ Red int }\n\nvar one = []*row{{Red: 1}}\n"},
        {"lib/a.go": "package lib\n"},
    ),
    "the package has its name, and an import takes it": (  # viper e42b933db
        {"yaml/a.go": 'package yaml\n\nvar yaml = 1\n', "yaml/b.go": "package yaml\n\nfunc get() int { return yaml }\n", "far/yaml/a.go": "package yaml\n\nconst N = 1\n"},
        {"yaml/a.go": None, "yaml/b.go": 'package yaml\n\nimport "tiny/c%/far/yaml"\n\nfunc get() int { return yaml.N }\n'},
    ),
    "one of another package": ({"lib/a.go": LIB, "far/a.go": "package far\n\nconst Limit = 1\n", "main.go": 'package main\n\nimport "tiny/c%/far"\n\nfunc main() { _ = far.Limit }\n'}, {"lib/a.go": NO_LIMIT}),
    "one inside a function": ({"lib/a.go": "package lib\n\nfunc Get() int {\n\tconst most = 1\n\treturn most\n}\n", "lib/b.go": "package lib\n\nfunc put(most int) int { return most }\n"}, {"lib/a.go": "package lib\n\nfunc Get() int {\n\treturn 1\n}\n"}),
}  # fmt: skip


def repository() -> tuple[dict[str, str], dict[str, str], Counter[tuple[str, int]]]:
    """Its files before and after, and the marked lines."""
    before, after = {"go.mod": "module tiny\n\ngo 1.24\n"}, {"go.mod": "module tiny\n\ngo 1.24\n"}
    for number, (old, new) in enumerate(CASES.values()):
        before |= {f"c{number}/{path}": text.replace("%", str(number)) for path, text in old.items()}
        after |= {f"c{number}/{path}": text.replace("%", str(number)) for path, text in {**old, **new}.items() if text is not None}
    marked = ((path, n) for path, text in after.items() for n, line in enumerate(text.splitlines(), 1) if line.endswith("// !"))
    return before, after, Counter(marked)


def test_who_still_uses_a_value_that_its_package_has_no_more(tmp_path) -> None:
    before, after, marked = repository()
    report = _report(tmp_path, before, after)
    impact = Counter((ref["file_path"], line) for gone in report["removed"] for ref in gone["referenced_by"] for line in ref["lines"])
    assert impact == marked and not any(gone["unclear"] for gone in report["removed"])
    found = [f for f in review(tmp_path / "repo", "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]
    assert Counter((e.path, e.line) for f in found for e in f.evidence) == marked
    assert all(
        e.note.startswith(f"still references `{f.title.split('`')[1]}`") for f in found for e in f.evidence
    )  # each name is told by itself


def test_a_value_that_one_system_loses_says_which(tmp_path) -> None:
    files = {
        "go.mod": "module tiny\n\ngo 1.24\n",
        "lib/a.go": "package lib\n\nconst Limit = 1\n",
        "main.go": 'package main\n\nimport "tiny/lib"\n\nfunc main() { _ = lib.Limit }\n',
    }
    files["own/a.go"] = 'package own\n\nimport . "tiny/lib"\n\nvar top = Limit\n'
    after = {**files, "lib/a.go": "package lib\n", "lib/b.go": "//go:build !windows\n\npackage lib\n\nconst Limit = 1\n"}
    report = _report(tmp_path, files, after)
    lost = [{"file_path": path, "lines": [5], "where": " on windows"} for path in ("main.go", "own/a.go")]
    assert [gone["referenced_by"] for gone in report["removed"]] == [lost]
    (found,) = [f for f in review(tmp_path / "repo", "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]
    assert [e.note for e in found.evidence] == ["still references `Limit` on windows"] * 2
    assert found.title.startswith(
        "lib/a.go does not give `Limit` any more on windows but 2 reference(s)"
    )  # all that a lead of the review says


@pytest.mark.parametrize(
    ("name", "path"), [("yaml", "gopkg.in/yaml.v3"), ("lru", "example.com/golang-lru/v2"), ("limit", "example.com/ratelimit")]
)
def test_an_import_that_is_not_here_can_have_the_name_now(tmp_path, name, path) -> None:
    """What it is called stands in its own source; a part of its path says it, as `yaml` does of `gopkg.in/yaml.v3`."""
    files = {
        "go.mod": "module tiny\n\ngo 1.24\n",
        "a.go": f"package tiny\n\nvar {name} = 1\n",
        "b.go": f"package tiny\n\nfunc get() {{ {name}.Get() }}\n",
    }
    after = {**files, "a.go": "package tiny\n", "b.go": f'package tiny\n\nimport "{path}"\n\nfunc get() {{ {name}.Get() }}\n'}
    lines = [ref["lines"] for gone in _report(tmp_path, files, after)["removed"] for ref in gone["referenced_by"]]
    assert lines == ([[5]] if name == "limit" else [])


def test_a_package_is_read_only_for_a_value_that_goes_and_then_once(tmp_path, monkeypatch) -> None:
    """The folder `unix` of golang.org/x/sys has hundreds of files: reading them took longer than all else that is asked of a commit."""
    read: Counter[tuple[object, ...]] = Counter()

    def counted(at: str, files: Iterable[tuple[str, bytes]], called: str = "", *, tests: bool = False) -> go_surface.Package:
        files = tuple(files)
        read[at, files, called, tests] += 1
        return read_package(at, files, called, tests=tests)

    monkeypatch.setattr(go_surface, "read_package", counted)
    lib = "package lib\n\nconst Limit = 1\n\nfunc one() int { return 1 }\n"
    files = {"go.mod": "module tiny\n\ngo 1.24\n", "lib/a.go": lib, "lib/b.go": "package lib\n\nvar top = Limit\n"}
    for n, (now, times) in enumerate([(lib.replace("return 1", "return 2"), set()), (lib.replace("const Limit = 1\n", ""), {1})]):
        report = _report(tmp_path / str(n), files, {**files, "lib/a.go": now})
        assert (set(read.values()), len(report["removed"])) == (times, len(times)), read
        read.clear()
        found = review(tmp_path / str(n) / "repo", "HEAD~1..HEAD").findings
        assert set(read.values()) <= {1} and sum(f.rule == "removed-still-referenced" for f in found) == len(times), read
        read.clear()


def test_a_value_that_goes_with_its_comment_leaves_no_note(tmp_path) -> None:
    """What reads it was looked for. Without the line that a tool obeys another file is in it, and nobody looks for who reads that."""
    embed = 'package lib\n\nimport _ "embed"\n\n//go:embed a.txt\nvar Text string\n'
    files = {"go.mod": "module tiny\n\ngo 1.24\n", "lib/a.go": LIB, "lib/b.go": embed}
    assert _report(tmp_path / "one", files, {**files, "lib/a.go": NO_LIMIT})["notes"] == []
    (note,) = _report(tmp_path / "two", files, {**files, "lib/b.go": embed.replace("a.txt", "b.txt")})["notes"]
    assert "lib/b.go" in note
