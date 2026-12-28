"""A side of a review whose graph is in the cache is not written out: its lines are read from git (code_intel/review/snapshot.py)."""

from __future__ import annotations

import io
import pickle
import subprocess
import tarfile
from pathlib import Path

import pytest

from code_intel.review import snapshot, sources, ts_member_uses
from code_intel.review.engine import review
from code_intel.review.snapshot import SnapshotBuilder, _load, laid_out, parsed_languages
from code_intel.review.sources import SnapshotFiles
from pipeline import ts_import_resolver, ts_parser, ts_real_paths
from pipeline.parse_cache import parse_session

#: a type that has a method of its own and the same one through a type of another module: only who reads that module knows that it stays
ORDER = """package shop

import "example.net/rates"

type Order struct{ rates.Rate }

func (o Order) Cents() int { return 1 }

func (o Order) Weight() int { return 2 }

func Price(n int) int { return n }
"""
SHORTER = 'package shop\n\nimport "example.net/rates"\n\ntype Order struct{ rates.Rate }\n'
VENDORED = {
    "vendor/modules.txt": "# example.net/rates v1.0.0\n## explicit\nexample.net/rates\n",
    "vendor/example.net/rates/rates.go": "package rates\n\ntype Rate struct{}\n\nfunc (r Rate) Cents() int { return 3 }\n",
}

#: {path: text} before, and what the change makes of it: every check that reads a line of the base has something to read
PROJECTS = {
    "python": (
        {
            "shop/__init__.py": "",
            "shop/cart.py": "def price(item):\n    return item.price\n\n\ndef total(items):\n    return sum(price(i) for i in items)\n",
            "shop/api.py": "from shop.cart import price, total\n\n\ndef checkout(items):\n    return total(items) + price(items[0])\n",
            "shop/broken.py": "def (:\n",
        },
        {"shop/cart.py": "def total(items, rate):\n    return sum(i.price * rate for i in items)\n", "shop/broken.py": "def (:\n\n"},
    ),
    "typescript": (
        {
            "tsconfig.json": "{}\n",
            "src/rates.ts": "export function rate(x: number) {\n  return x * 2\n}\nexport const one = 1\n",
            "src/bill.ts": 'import { rate } from "./rates"\n\nexport const bill = (x: number) => rate(x)\n',
        },
        {"src/rates.ts": "export const one = 1\n"},
    ),
    "go": (
        {
            "go.mod": "module example.com/shop\n\ngo 1.24\n",
            "shop.go": "package shop\n\nfunc Price(n int) int { return n }\n\nfunc Total(n int) int { return Price(n) }\n",
            "user/user.go": 'package user\n\nimport "example.com/shop"\n\nfunc Use() int { return shop.Price(1) }\n',
        },
        {"shop.go": "package shop\n\nfunc Total(n int, m int) int { return n * m }\n"},
    ),
    "go with a vendor folder": (
        {"go.mod": "module example.com/shop\n\ngo 1.24\n\nrequire example.net/rates v1.0.0\n", "order.go": ORDER, **VENDORED},
        {"order.go": SHORTER},
    ),
    "go with a workspace's vendor folder": (
        {
            "go.work": "go 1.24\n\nuse ./shop\n",
            "shop/go.mod": "module example.com/shop\n\ngo 1.24\n\nrequire example.net/rates v1.0.0\n",
            "shop/order.go": ORDER,
            **VENDORED,
        },
        {"shop/order.go": SHORTER},
    ),
}


@pytest.fixture
def written(monkeypatch) -> list[str]:
    """The commits whose files are written into a folder."""
    out: list[str] = []
    real = snapshot.extract
    monkeypatch.setattr(snapshot, "extract", lambda repo, sha, *rest, **more: (out.append(sha), real(repo, sha, *rest, **more))[1])
    return out


def _project(git_repo, language: str, more: dict[str, str] | None = None):
    before, after = PROJECTS[language]
    repo = git_repo("shop")
    for path, text in {**before, **(more or {})}.items():
        repo.write(path, text)
    base = repo.commit("before")
    for release in ("v1.0.0", "shop/v1.0.0"):  # of a module at the top, and of one in a folder: others may use what it exports
        repo.git("tag", release)
    for path, text in after.items():
        repo.write(path, text)
    return repo, base, repo.commit("after")


def _said(repo, base: str, head: str, cache: Path) -> dict[str, object]:
    said = review(repo.path, f"{base}...{head}", cache_dir=cache).to_dict()
    said.pop("stats")
    return said


@pytest.mark.parametrize("language", PROJECTS)
def test_what_is_in_the_cache_is_not_written_out_and_the_review_is_the_same(git_repo, tmp_path, written, language):
    repo, base, head = _project(git_repo, language)
    first = _said(repo, base, head, tmp_path / "cache")
    assert written == [base, head] and first["findings"]
    written.clear()
    again = _said(repo, base, head, tmp_path / "cache")
    assert again == first
    assert written == []


@pytest.mark.parametrize(
    ("changes_alias", "case_variant"),
    [(False, False), (True, False), (False, True)],
    ids=("extends", "reference-changes", "case-insensitive-extends"),
)
def test_cached_member_recheck_reads_the_pinned_sides(git_repo, tmp_path, written, monkeypatch, changes_alias, case_variant):
    repo = git_repo("shop")
    config = "jsconfig.json"
    if case_variant:
        parent = tmp_path.parent
        alternative = parent.with_name(parent.name.swapcase())
        if not alternative.exists() or not alternative.samefile(parent):
            pytest.skip("requires a case-insensitive snapshot volume")
        config = "JSConfig.json"
    if changes_alias:
        repo.write(config, '{"references": [{"path": "./settings"}]}')
        settings = "settings/tsconfig.json"
    else:
        repo.write(config, '{"extends": "./settings/base.json"}')
        settings = "Settings/Base.json" if case_variant else "settings/base.json"
    (repo.path / "tsconfig.json").symlink_to('{"compilerOptions":{"paths":{"@order":["./other.ts"]}}}')
    repo.write(settings, '{"compilerOptions":{"paths":{"@order":["../order.ts"]}}}')
    repo.write("order.ts", "export class Order { total() { return 1 } }\n")
    repo.write("other.ts", "class Backup { total() { return 2 } }\nexport { Backup as Order };\n")
    repo.write("one.ts", 'import { Order } from "@order";\nexport const one = (order: Order) => order.total();\n')
    repo.write("frontend/two.ts", 'import { Order } from "@order";\nexport const two = (order: Order) => order.total();\n')
    repo.write("paid.ts", 'import { Order } from "./order";\nexport class Paid extends Order { override total() { return 3 } }\n')
    base = repo.commit("before")
    repo.write("order.ts", "export class Order { amount() { return 1 } }\n")
    if changes_alias:
        repo.write(settings, '{"compilerOptions":{"paths":{"@order":["../other.ts"]}}}')
    head = repo.commit("after")
    cache = tmp_path / "cache"
    first = review(repo.path, f"{base}...{head}", cache_dir=cache)
    errors = [f for f in first.findings if f.rule == "removed-still-referenced" and f.severity == "error"]
    sites = {(site.path, site.line) for f in errors for site in f.evidence}
    assert ("paid.ts", 2) in sites
    assert {site for site in sites if site[0] in {"one.ts", "frontend/two.ts"}} == (
        set() if changes_alias else {("one.ts", 2), ("frontend/two.ts", 2)}
    )

    copies = _record_ts_graph_copies(monkeypatch)
    written.clear()
    expected = first.to_dict()
    expected.pop("stats")
    assert _said(repo, base, head, cache) == expected
    if case_variant:
        with SnapshotBuilder(repo.path, cache) as builder:
            side = builder.at(base)
            files = SnapshotFiles(side)
            resolver = ts_import_resolver.ModuleResolver(side.root, ["order.ts", "one.ts"], repository=files, source=files.source)
            assert not side.root.exists()
            resolved = resolver.resolve("@order", "one.ts")
            assert resolved is not None and resolved.path == "order.ts"
    assert (written, copies) == ([], [])


def test_cached_review_leaves_the_typescript_build_handover_intact(git_repo, tmp_path, monkeypatch):
    repo, base, head = _project(git_repo, "python")
    cache = tmp_path / "cache"
    _said(repo, base, head, cache)
    parsed = ts_parser.parse_file("unrelated.ts", b"export const one = 1")
    other_build = tmp_path / "other-build"
    resolver = ts_import_resolver.ModuleResolver(other_build, ())
    monkeypatch.setitem(ts_import_resolver.LOADED, other_build, resolver)

    with parse_session() as session:
        session.typescript["unrelated.ts"] = parsed, {}
        _said(repo, base, head, cache)
        assert session.typescript["unrelated.ts"][0] is parsed

    assert ts_import_resolver.LOADED[other_build] is resolver


def test_an_alias_file_edit_without_member_loss_does_not_copy_the_graph(git_repo, tmp_path, written, monkeypatch):
    repo = git_repo("shop")
    repo.write("order.ts", "export type Contract = { total(): number };\nexport const version = 1;\n")
    repo.write("paid.ts", 'import { Contract } from "./order";\nexport class Paid implements Contract { total() { return 3 } }\n')
    base = repo.commit("before")
    repo.write("order.ts", "export type Contract = { total(): number; currency?: string };\nexport const version = 2;\n")
    head = repo.commit("after")
    cache = tmp_path / "cache"
    first = _said(repo, base, head, cache)

    copies = _record_ts_graph_copies(monkeypatch)
    written.clear()
    assert _said(repo, base, head, cache) == first
    assert (written, copies) == ([], [])


def _record_ts_graph_copies(monkeypatch):
    copies = []
    original = ts_real_paths.ts_alone

    def copy(graph, *args, **kwargs):
        copies.append(id(graph))
        return original(graph, *args, **kwargs)

    monkeypatch.setattr(ts_member_uses, "ts_alone", copy, raising=False)
    monkeypatch.setattr(ts_real_paths, "ts_alone", copy)
    return copies


@pytest.mark.parametrize("language", [name for name in PROJECTS if "vendor" in name])
def test_a_method_that_a_vendored_type_still_gives_is_not_told(git_repo, tmp_path, language):
    repo, base, head = _project(git_repo, language)
    for _turn in ("built", "from the cache"):
        said = " ".join(f.title for f in review(repo.path, f"{base}...{head}", cache_dir=tmp_path / "cache").findings)
        assert "Weight" in said and "Price" in said and "Cents" not in said


def test_open_edits_read_a_vendor_folder_that_git_ignores(git_repo, tmp_path):
    before, after = PROJECTS["go with a vendor folder"]
    repo = git_repo("shop")
    for path, text in {**before, ".gitignore": "/vendor/\n"}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.git("tag", "v1.0.0")
    for path, text in after.items():
        repo.write(path, text)
    for _turn in ("built", "from the cache"):
        said = " ".join(f.title for f in review(repo.path, cache_dir=tmp_path / "cache").findings)
        assert "Weight" in said and "Price" in said and "Cents" not in said


def test_only_the_new_side_is_written_where_the_base_is_in_the_cache(git_repo, tmp_path, written):
    repo, base, head = _project(git_repo, "python")
    with SnapshotBuilder(repo.path, cache_dir=tmp_path / "cache") as builder:
        builder.at(base)
    written.clear()
    assert _said(repo, base, head, tmp_path / "cache") == _said(repo, base, head, tmp_path / "other")
    assert written[0] == head and written.count(base) == 1  # that one for the empty cache


@pytest.mark.parametrize(
    ("attributes", "needed"),
    [
        ("*.py text eol=crlf", True),
        ("notes.txt text working-tree-encoding=UTF-16LE", True),
        ("*.py filter=louder", True),
        ("shop/cart.py export-subst", False),  # git fills it in for a commit only, and a tree is asked for
    ],
)
def test_files_that_git_writes_otherwise_are_read_from_the_folder(git_repo, tmp_path, written, attributes, needed):
    repo, base, head = _project(
        git_repo,
        "python",
        {
            ".gitattributes": f"{attributes}\n",
            "notes.txt": "text",
            "shop/cart.py": "VERSION = '$Format:%h$'\n\n\n" + PROJECTS["python"][0]["shop/cart.py"],
        },
    )
    if "filter" in attributes:
        repo.git("config", "filter.louder.smudge", "tr a-z A-Z")
    first = _said(repo, base, head, tmp_path / "cache")
    written.clear()
    assert _said(repo, base, head, tmp_path / "cache") == first
    assert (base in written) is needed


@pytest.mark.parametrize(
    "other",
    [
        {"asked": 5},
        {"asked": {"names": 5}},
        {"asked": {"names": ["tsconfig.json"]}},
        {"asked": {"links": 5}},
        {"files": 5},
        {"files": [[]]},
        {"languages": None},
        {"languages": [[]]},
    ],
    ids=str,
)
def test_a_cache_of_another_form_is_built_anew(git_repo, tmp_path, other):
    """It lies in the repository, which may bring one of its own."""
    repo, base, head = _project(git_repo, "python")
    first = _said(repo, base, head, tmp_path / "cache")
    kept = sorted((tmp_path / "cache").glob("*.pickle"))
    assert len(kept) == 2
    for path in kept:
        said = _load(path, repo.path)
        assert said is not None
        path.write_bytes(pickle.dumps(tuple(said._replace(**other)), protocol=5))
        assert _load(path, repo.path) is None
    assert _said(repo, base, head, tmp_path / "cache") == first
    assert all(_load(path, repo.path) is not None for path in kept)


def test_the_folder_is_written_when_somebody_asks_for_it(git_repo, tmp_path, written):
    repo, base, _head = _project(git_repo, "python")
    with SnapshotBuilder(repo.path, cache_dir=tmp_path / "cache") as builder:
        fresh = builder.at(base)
    written.clear()
    with SnapshotBuilder(repo.path, cache_dir=tmp_path / "cache") as builder:
        kept = builder.at(base)
        assert not kept.root.exists() and not written
        assert kept.files == fresh.files
        assert parsed_languages(kept) == parsed_languages(fresh) and "python" in parsed_languages(kept)
        assert kept.lines("shop/cart.py") == PROJECTS["python"][0]["shop/cart.py"].splitlines()
        assert (laid_out(kept) / "shop/cart.py").read_text() == PROJECTS["python"][0]["shop/cart.py"]
        assert laid_out(kept) == kept.root and written == [base]
    with pytest.raises(FileNotFoundError):  # the review is over: nothing is written behind it
        laid_out(kept)


@pytest.mark.parametrize("links", [False, True])
def test_nothing_is_written_outside_whatever_the_archive_says(tmp_path, monkeypatch, links):
    """Git makes no such archive of its own; a repository of somebody else can hold any tree."""
    (tmp_path / "beside").mkdir()
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        for name, leads_to in (("sub/a.py", None), ("up", ".."), ("sub/way", "../../beside"), ("in", "sub"), ("same.py", "sub/a.py")):
            member = tarfile.TarInfo(name)
            member.type, member.linkname = (tarfile.SYMTYPE, leads_to) if leads_to else (tarfile.REGTYPE, "")
            tar.addfile(member, io.BytesIO())
        for name in (
            "up/b.py",
            "sub/way/c.py",
            "../d.py",
            "sub/../../e.py",
            str(tmp_path / "f.py"),
            "..",
            "in/g.py",
            "same.py",
            "sub/h.py",
        ):
            member = tarfile.TarInfo(name)
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
    (tmp_path / "archive.tar").write_bytes(data.getvalue())
    real = subprocess.Popen
    said = ["cat", str(tmp_path / "archive.tar")]
    monkeypatch.setattr(
        snapshot.subprocess,
        "Popen",
        lambda argv, *args, **more: real(said if "archive" in argv else argv, *args, **{**more, "cwd": tmp_path}),
    )
    monkeypatch.setattr(snapshot, "_files_of", lambda repo, tree: set[str]())  # there is no repository
    snapshot.extract(tmp_path, "0" * 40, tmp_path / "out", links=links)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["archive.tar", "beside", "out"] and not list((tmp_path / "beside").iterdir())
    assert (tmp_path / "out/sub/h.py").read_text() == "x" and (tmp_path / "out/sub/a.py").read_text() == ""


CONVERTED = ("scripts/run[1].bat", "notes[wide].wide")
ATTRIBUTES = "*.bat text eol=crlf\n*.wide text working-tree-encoding=UTF-16LE\n_version.py export-subst\n"


def _conversion_inputs(root: Path) -> None:
    (root / ".gitattributes").write_text(ATTRIBUTES)
    (root / "scripts").mkdir()
    (root / CONVERTED[0]).write_bytes(b"@echo off\nrem a quoted line\n")
    (root / "scripts/run1.bat").write_bytes(b"decoy")
    (root / CONVERTED[1]).write_bytes("café\n".encode("utf-16-le"))
    (root / "_version.py").write_text("VERSION = '$Format:%h$'\n")


@pytest.fixture
def archives(monkeypatch):
    """The literal pathspecs sent to each real archive. An empty tuple means the whole tree."""
    found = []
    real = snapshot.subprocess.Popen

    def opened(argv, *args, **kwargs):
        if "archive" in argv:
            paths = tuple(argv[argv.index("--") + 1 :]) if "--" in argv else ()
            found.append((paths, "--literal-pathspecs" in argv))
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(snapshot.subprocess, "Popen", opened)
    return found


def test_a_warm_review_writes_just_its_converted_files(git_repo, tmp_path, archives, monkeypatch):
    repo = git_repo("shop")
    before, after = PROJECTS["python"]
    for path, text in before.items():
        repo.write(path, text)
    _conversion_inputs(repo.path)
    base = repo.commit("before")
    for path, text in after.items():
        repo.write(path, text)
    head = repo.commit("after")

    expected_paths = set(CONVERTED)
    cache = tmp_path / "cache"
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        cold = builds.pair(base, head)[:2]
        cold_bytes = [{path: (side.root / path).read_bytes() for path in CONVERTED} for side in cold]
        cold_lines = [{path: side.lines(path) for path in (*CONVERTED, "_version.py")} for side in cold]
    assert cold_bytes[0][CONVERTED[0]] == b"@echo off\r\nrem a quoted line\r\n"
    assert cold_bytes[0][CONVERTED[1]] == "café\n".encode("utf-16-le")
    cold_report = _said(repo, base, head, tmp_path / "cold-report")
    archives.clear()

    checked = []
    read = sources.read_file

    def disk(root, path):
        checked.append(path)
        return read(root, path)

    monkeypatch.setattr(sources, "read_file", disk)
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        warm = builds.pair(base, head)[:2]
        assert len(archives) == 2 and all(set(paths) == expected_paths and literal for paths, literal in archives)
        assert all(not side.root.exists() for side in warm)
        for side, bytes_, lines in zip(warm, cold_bytes, cold_lines, strict=True):
            assert {path: side.source(path) for path in CONVERTED} == bytes_
            assert {path: side.lines(path) for path in (*CONVERTED, "_version.py")} == lines
            assert side.lines("_version.py") == ["VERSION = '$Format:%h$'"]
            assert side.source("shop/api.py") == before["shop/api.py"].encode()
        assert checked == list(CONVERTED) * 4
    assert _said(repo, base, head, cache) == cold_report


def test_warm_typescript_member_recheck_keeps_the_selective_archives(git_repo, tmp_path, archives):
    repo = git_repo("shop")
    repo.write("order.ts", "export interface Order { id: string; total: number }\n")
    repo.write("pay.ts", 'import type { Order } from "./order";\nexport function price(order: Order) { return order.total; }\n')
    _conversion_inputs(repo.path)
    base = repo.commit("before")
    repo.write("order.ts", "export interface Order { id: string }\n")
    head = repo.commit("after")
    cache = tmp_path / "cache"
    cold = _said(repo, base, head, cache)
    findings = cold["findings"]
    assert isinstance(findings, list) and any("total" in finding["title"] for finding in findings)
    archives.clear()

    assert _said(repo, base, head, cache) == cold
    assert len(archives) == 2
    assert all(set(paths) == set(CONVERTED) and literal for paths, literal in archives)
    archives.clear()

    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        for side in builds.pair(base, head)[:2]:
            assert not side.root.exists()
            assert side.source(CONVERTED[0]) == b"@echo off\r\nrem a quoted line\r\n"
            root = laid_out(side)
            assert laid_out(side) == root
            assert (root / "pay.ts").is_file() and (root / "order.ts").is_file()
    assert sum(not paths for paths, _ in archives) == 2
    assert len(archives) == 4
    assert all(set(paths) == set(CONVERTED) and literal for paths, literal in archives if paths)


def test_a_selective_archive_includes_export_ignored_paths(git_repo, tmp_path, archives):
    repo = git_repo("shop")
    _conversion_inputs(repo.path)
    attrs = repo.path / ".gitattributes"
    attrs.write_text(ATTRIBUTES + "*.wide export-ignore\n")
    sha = repo.commit("base")
    out = tmp_path / "snapshot"
    written = snapshot.extract(repo.path, sha, out, paths=CONVERTED)
    assert set(written) == set(CONVERTED)
    assert (out / CONVERTED[1]).read_bytes() == "café\n".encode("utf-16-le")
    assert sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()) == sorted(CONVERTED)
    assert archives == [(tuple(sorted(CONVERTED)), True), ((CONVERTED[1],), True)]


def test_a_cache_entry_without_the_conversion_list_is_rebuilt(git_repo, tmp_path, written):
    repo, base, _head = _project(git_repo, "python")
    cache = tmp_path / "cache"
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        builds.at(base)
    (saved,) = cache.glob("*.pickle")
    value = _load(saved, repo.path)
    assert value is not None
    # A file of the old format under the new version must still be rejected.
    saved.write_bytes(pickle.dumps(tuple(value)[:4], protocol=5))
    written.clear()
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        assert builds.at(base).root.is_dir()
    assert written == [base]


@pytest.mark.parametrize("layout_requested", [False, True])
def test_finishing_an_unjudged_graph_keeps_its_converted_paths(git_repo, tmp_path, archives, layout_requested):
    repo = git_repo("shop")
    repo.write(".gitattributes", "*.bat text eol=crlf\n")
    repo.write("run.bat", "@echo off\n")
    repo.write("order.py", "def total():\n    return 3\n")
    sha = repo.commit("order")
    cache = tmp_path / "cache"
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        builds.at(sha, judged=False)
    (saved,) = cache.glob("*.pickle")
    unjudged = _load(saved, repo.path)
    assert unjudged is not None and not unjudged.judged and unjudged.converted == ["run.bat"]

    archives.clear()
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        if layout_requested:
            warm = builds.at(sha, judged=False)
            assert archives == [(("run.bat",), True)]
            laid_out(warm)
        finished = builds.at(sha)
        assert finished.root.is_dir() and finished.converted is None
        assert sum(not paths for paths, _ in archives) == 1
    judged = _load(saved, repo.path)
    assert judged is not None and judged.judged and judged.converted == ["run.bat"]
    assert judged.files == unjudged.files

    archives.clear()
    with SnapshotBuilder(repo.path, cache_dir=cache) as builds:
        warm = builds.at(sha)
        assert not warm.root.exists()
        assert warm.source("run.bat") == b"@echo off\r\n"
        assert warm.source("order.py") == b"def total():\n    return 3\n"
    assert archives == [(("run.bat",), True)]
    assert _load(saved, repo.path) is not None
