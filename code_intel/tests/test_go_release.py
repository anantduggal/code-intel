"""What a Go module has promised to those outside (go.dev/ref/mod, "Versions" and "Mapping versions to commits")."""

from __future__ import annotations

import os
import subprocess
import time
from functools import partial
from pathlib import Path

import pytest

from code_intel.review import go_release
from code_intel.review.go_release import GoReleases
from code_intel.review.snapshot import WORKTREE


def _repo(root: Path, module: str, tags: tuple[str, ...], folder: str = "") -> Path:
    files = {
        f"{folder}go.mod": f"// a shop\nmodule {module} // moved\n\ngo 1.24\n",
        f"{folder}cart/cart.go": "// Package cart.\npackage cart\n\nfunc Total() {}\n",
        f"{folder}cmd/shop/main.go": "package main\n\nfunc Main() {}\n",
        f"{folder}internal/db/db.go": "package db\n\nfunc Open() {}\n",
        f"{folder}README.md": f"# Shop\n\n    go get {module}\n",
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "one"], *(["tag", tag] for tag in tags)):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=root, check=True)
    return root


PROMISED = {
    "a first stable release": ("example.com/shop", ("v0.9.0", "v1.2.0", "v1.10.0"), "", "v1.10.0"),
    "the later of two": ("example.com/shop", ("v1.2.0", "v1.3.0"), "", "v1.3.0"),
    "only versions before 1": ("example.com/shop", ("v0.6.1", "v0.6.2"), "", ""),
    "only a pre-release": ("example.com/shop", ("v1.0.0-rc.1",), "", ""),
    "tags of something else": ("example.com/shop", ("server-v2.1.0", "v1", "nightly"), "", ""),
    "a second major version": ("example.com/shop/v2", ("v1.5.0", "v2.0.1"), "", "v2.0.1"),
    "a release that is not of its path": ("example.com/shop", ("v2.0.0",), "", ""),
    "a module in a folder": ("example.com/shop/tools", ("v3.0.0", "tools/v1.1.0"), "tools/", "tools/v1.1.0"),
    "a folder for the major version": ("example.com/shop/v3", ("v3.1.0",), "v3/", "v3.1.0"),
    "a folder whose name only ends so": ("example.com/shop/apiv2/v2", ("apiv2/v2.1.0", "api/v2.0.0"), "apiv2/", "apiv2/v2.1.0"),
    "version 0 of gopkg.in": ("gopkg.in/shop.v0", ("v0.3.0",), "", ""),
    "gopkg.in": ("gopkg.in/shop.v3", ("v3.0.1", "v2.4.0"), "", "v3.0.1"),
}


@pytest.mark.parametrize("name", PROMISED)
def test_the_release_that_promises(tmp_path: Path, name: str) -> None:
    module, tags, folder, release = PROMISED[name]
    releases = GoReleases(_repo(tmp_path, module, tags, folder), "HEAD")
    assert releases.releases_of(f"{folder}cart") == [release] * bool(release)
    assert releases.promised(f"{folder}cart/cart.go", "Total") is bool(release)


@pytest.mark.parametrize("path, name", [("cmd/shop/main.go", "Main"), ("internal/db/db.go", "Open")])
def test_what_nobody_outside_can_import_is_never_promised(tmp_path: Path, path: str, name: str) -> None:
    assert GoReleases(_repo(tmp_path, "example.com/shop", ("v1.0.0",)), "HEAD").promised(path, name) is False


def test_a_module_that_nobody_can_fetch_promises_nothing(tmp_path: Path) -> None:
    assert GoReleases(_repo(tmp_path / "one", "shop", ("v1.0.0",)), "HEAD").promised("cart/cart.go", "Total") is False
    assert GoReleases(_repo(tmp_path / "two", "shop", ()), "HEAD").promised("cart/cart.go", "Total") is False


def test_a_clone_without_tags_cannot_tell(tmp_path: Path) -> None:
    releases = GoReleases(_repo(tmp_path, "example.com/shop", ()), "HEAD")
    assert releases.promised("cart/cart.go", "Total") is None and releases.promised("internal/db/db.go", "Open") is False
    assert releases.unknown.endswith("`git fetch --tags` brings them")


def test_a_clone_that_is_cut_off_cannot_tell_and_what_it_names_brings_the_release(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "whole", "example.com/shop", ("v1.0.0",))
    _commit(repo, "cart/more.go", "package cart\n")
    _commit(repo, "cart/more.go", "package cart\n\n// more\n")
    subprocess.run(["git", "clone", "-q", "--depth", "1", repo.as_uri(), "cut"], cwd=tmp_path, check=True)
    subprocess.run(["git", "fetch", "-q", "--depth", "1", "--tags"], cwd=tmp_path / "cut", check=True)
    assert GoReleases(tmp_path / "cut", "HEAD").promised("cart/cart.go", "Total") is True  # the tag itself is there
    subprocess.run(["git", "tag", "-d", "v1.0.0"], cwd=tmp_path / "cut", check=True, capture_output=True)
    cut = GoReleases(tmp_path / "cut", "HEAD")
    assert cut.promised("cart/cart.go", "Total") is None
    subprocess.run(["git", "fetch", "-q", *cut.unknown.split("`")[1].split()[2:]], cwd=tmp_path / "cut", check=True)
    assert GoReleases(tmp_path / "cut", "HEAD").promised("cart/cart.go", "Total") is True


def test_a_release_that_git_cannot_read_stops_nothing(tmp_path: Path) -> None:
    """A clone without the old files (`--filter=blob:none`) whose origin is gone."""
    repo = _repo(tmp_path / "whole", "example.com/shop", ("v1.0.0",))
    _commit(repo, "cart/cart.go", "package cart\n\n// changed\nfunc Total() {}\n")
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=repo, check=True)
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", repo.as_uri(), "part"], cwd=tmp_path, check=True)
    repo.rename(tmp_path / "gone")
    part = GoReleases(tmp_path / "part", "HEAD")
    assert part.promised("cart/cart.go", "Total") is None and part.unknown == "git could not read the files of a release"


def _commit(repo: Path, path: str, text: str) -> None:
    (repo / path).write_text(text)
    for command in (["add", "-A"], ["commit", "-qm", "more"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=repo, check=True)


def test_a_release_after_the_commit_does_not_count(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "example.com/shop", ("v0.1.0",))
    _commit(repo, "cart/more.go", "package cart\n")
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    assert GoReleases(repo, "HEAD~1").promised("cart/cart.go", "Total") is False
    assert GoReleases(repo, "HEAD").promised("cart/cart.go", "Total") is True


RELEASED = """/*
package main
*/
package cart

// Tax will come later.
type Till struct{}

func (t *Till) Open() {}

type (
	Old  = Till
	Many []Till
)

var First, Second = 1, 2

const Later = "Sum"
"""
AFTERWARDS = {
    "named in a comment": ("func Tax() {}", "Tax", False),
    "named in a text": ("func Sum() {}", "Sum", False),
    "the name of a method": ("func Open() {}", "Open", False),
    "only in a test": ("func Helper() {}", "Helper", False),
    "only in a program beside it": ("func Write() {}", "Write", False),
    "only in a package below": ("func Below() {}", "Below", False),
    "a type": ("", "Till", True),
    "in a file that is kept out of diffs": ("", "Made", True),
    "an alias, in a group": ("", "Old", True),
    "another type of the group": ("", "Many", True),
    "a variable that became a function": ("", "Second", True),
    "only for one system": ("func Disk() {}", "Disk", True),
    "only with `-tags debug`": ("func Trace() {}", "Trace", False),
}


def test_the_settings_of_a_user_change_nothing(tmp_path: Path) -> None:
    """With `grep.lineNumber` the output of `git grep`, read as Go, lost the types of a group."""
    repo = _repo(tmp_path, "example.com/shop", ())
    _commit(repo, "cart/till.go", RELEASED)
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    for setting in (
        "log.showSignature=true",
        "log.date=relative",
        "grep.lineNumber=true",
        "grep.column=true",
        "color.ui=always",
        "column.ui=always",
        "tag.sort=-refname",
    ):
        subprocess.run(["git", "config", *setting.split("=", 1)], cwd=repo, check=True)
    releases = GoReleases(repo, "HEAD")
    names = ("Total", "Till", "Old", "Many", "Second", "Later", "Tax", "Sum")
    assert [name for name in names if releases.promised("cart/till.go", name)] == ["Total", "Till", "Old", "Many", "Second", "Later"]


@pytest.mark.parametrize("case", AFTERWARDS)
def test_only_what_the_release_declares_was_promised(tmp_path: Path, case: str) -> None:
    added, name, promised = AFTERWARDS[case]
    repo = _repo(tmp_path, "example.com/shop", ())
    (repo / "cart/below").mkdir()
    _commit(repo, "cart/below/below.go", "package below\n\nfunc Below() {}\n")
    _commit(repo, "cart/till.go", RELEASED)
    _commit(repo, "cart/made.pb.go", "package cart\n\nfunc Made() {}\n")
    _commit(repo, ".gitattributes", "*.pb.go -diff\n")
    _commit(repo, "cart/till_test.go", "package cart\n\nfunc Helper() {}\n")
    _commit(repo, "cart/gen.go", "//go:build ignore\n\npackage main\n\nfunc Write() {}\n")
    _commit(repo, "cart/trace.go", "//go:build debug\n\npackage cart\n\nfunc Trace() {}\n")
    _commit(repo, "cart/disk_windows.go", "package cart\n\nfunc Disk() {}\n")
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    _commit(repo, "cart/more.go", f"package cart\n\n{added}\n")
    assert GoReleases(repo, "HEAD").promised("cart/more.go", name) is promised


@pytest.mark.parametrize("between", [0, 1], ids=["from the commit before the change", "from an older one"])
def test_a_release_on_a_branch_of_its_own_counts_as_well(tmp_path: Path, between: int) -> None:
    """Go takes a tag wherever it is; many projects tag on a branch for each version only."""
    repo = _repo(tmp_path, "example.com/shop", ())
    for command in (
        ["checkout", "-qb", "release-1.0"],
        ["commit", "-q", "--allow-empty", "-m", "1.0"],
        ["tag", "v1.0.0"],
        ["checkout", "-q", "-"],
    ):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=repo, check=True)
    for i in range(between + 1):
        _commit(repo, "cart/more.go", f"package cart\n\nfunc More() {{}} // {i}\n")
    releases = GoReleases(repo, "HEAD~1", "HEAD")
    assert releases.promised("cart/cart.go", "Total") is True and not releases.promised("cart/more.go", "More")


def _run(repo: Path, *commands: str) -> None:
    for command in commands:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command.split()], cwd=repo, check=True, capture_output=True
        )


@pytest.mark.parametrize("branch", ["main", "release-1.1"])
def test_a_release_inside_the_change_is_a_part_of_it(tmp_path: Path, branch: str) -> None:
    """`v1.0.0..HEAD`: that v1.1.0 is without the function already is what the review has to say."""
    repo = _repo(tmp_path, "example.com/shop", ("v1.0.0",))
    _run(repo, f"checkout -q -B {branch}")
    _commit(repo, "cart/cart.go", "package cart\n")
    _run(repo, "tag v1.1.0")
    _commit(repo, "cart/more.go", "package cart\n")
    assert GoReleases(repo, "v1.0.0", "HEAD").promised("cart/cart.go", "Total") is True
    assert GoReleases(repo, "v1.0.0", WORKTREE).promised("cart/cart.go", "Total") is True


def test_a_release_inside_the_change_that_still_has_the_name_promised_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "example.com/shop", ("v1.0.0",))
    _commit(repo, "cart/more.go", "package cart\n\nfunc More() {}\n")
    _run(repo, "tag before")
    _commit(repo, "cart/other.go", "package cart\n")
    _run(repo, "tag v1.1.0")
    _commit(repo, "cart/more.go", "package cart\n")
    _run(repo, "tag v1.2.0")
    assert GoReleases(repo, "before", "HEAD").promised("cart/more.go", "More") is True
    assert GoReleases(repo, "before", "HEAD").promised("cart/more.go", "Never") is False


def test_a_change_that_is_not_committed_comes_after_every_release(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "example.com/shop", ())
    _run(repo, "checkout -qb release-1.0", "commit -q --allow-empty -m 1.0", "tag v1.0.0", "checkout -q -")
    assert GoReleases(repo, "HEAD", WORKTREE).promised("cart/cart.go", "Total") is True


@pytest.mark.parametrize("foreign", ["module example.com/upstream\n", None], ids=["of another module", "of something without a go.mod"])
def test_a_higher_tag_that_is_none_of_the_module_hides_no_release(tmp_path: Path, foreign: str | None) -> None:
    """A fork has the tags of its upstream as well."""
    repo = _repo(tmp_path, "example.com/shop", ("v1.2.0",))
    _run(repo, "checkout -q --orphan other", "rm -rfq .")
    _commit(repo, "go.mod" if foreign else "README", foreign or "something else\n")
    _run(repo, "tag v1.9.0", "checkout -q -f v1.2.0")
    _commit(repo, "cart/more.go", "package cart\n")
    assert GoReleases(repo, "HEAD~1", "HEAD").promised("cart/cart.go", "Total") is True


def test_a_go_mod_that_git_cannot_bring_is_not_one_that_is_missing(tmp_path: Path) -> None:
    """The release may be of another module: the clone without old files cannot tell."""
    repo = _repo(tmp_path / "whole", "example.com/old", ("v1.0.0",))
    _commit(repo, "go.mod", "module example.com/shop\n")
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=repo, check=True)
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", repo.as_uri(), "part"], cwd=tmp_path, check=True)
    repo.rename(tmp_path / "gone")
    part = GoReleases(tmp_path / "part", "HEAD")
    assert part.promised("cart/cart.go", "Total") is None and part.unknown == "git could not read the files of a release"


def test_an_origin_that_does_not_answer_is_asked_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    releases, asked = GoReleases(_repo(tmp_path, "example.com/shop", ("v1.0.0",)), "HEAD"), []

    def silent(repo: Path, *args: str, ask=go_release.git, **more):
        if args[0] != "cat-file":
            return ask(repo, *args, **more)
        asked.append(args)
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(go_release, "git", silent)
    for name in ("Total", "Other"):
        assert releases.promised("cart/cart.go", name) is None and releases.promised("db/db.go", name) is None
    assert len(asked) == 1


def test_a_release_later_than_the_change_does_not_count(tmp_path: Path) -> None:
    """Also where it does not hold the change as reviewed, as after a squash."""
    repo = _repo(tmp_path, "example.com/shop", ())
    _commit(repo, "cart/more.go", "package cart\n")
    subprocess.run(["git", "checkout", "-qb", "main-2", "HEAD~1"], cwd=repo, check=True)
    later = {"GIT_COMMITTER_DATE": "2099-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2099-01-01T00:00:00Z"}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "squashed"],
        cwd=repo,
        check=True,
        env=os.environ | later,
    )
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    said = subprocess.run(["git", "log", "--all", "--format=%H", "--grep=more"], cwd=repo, capture_output=True, text=True, check=True)
    assert GoReleases(repo, "main-2~1", said.stdout.strip()).promised("cart/cart.go", "Total") is False


@pytest.mark.parametrize(("before", "promised"), [("module example.com/old\n", False), (None, True)], ids=["another path", "no go.mod yet"])
def test_a_release_is_one_of_the_module_that_its_own_go_mod_names(tmp_path: Path, before: str | None, promised: bool) -> None:
    repo = _repo(tmp_path, "example.com/shop", ())
    if before is None:
        subprocess.run(["git", "rm", "-q", "go.mod"], cwd=repo, check=True)
        _commit(repo, "cart/more.go", "package cart\n")
    else:
        _commit(repo, "go.mod", before)
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    _commit(repo, "go.mod", "module example.com/shop\n")
    assert GoReleases(repo, "HEAD").promised("cart/cart.go", "Total") is promised


@pytest.mark.parametrize("changed", ["cart/cart.go", "go.mod"])
def test_an_origin_that_does_not_answer_ends_the_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str) -> None:
    """A clone without the old files asks its origin for them."""
    repo = _repo(tmp_path / "whole", "example.com/shop", ("v1.0.0",))
    _commit(repo, changed, (repo / changed).read_text() + "\n// changed\n")
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=repo, check=True)
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", repo.as_uri(), "part"], cwd=tmp_path, check=True)
    for setting in (("protocol.ext.allow", "always"), ("remote.origin.url", "ext::sleep 20")):
        subprocess.run(["git", "config", *setting], cwd=tmp_path / "part", check=True)
    monkeypatch.setattr(go_release, "git", partial(go_release.git, timeout=1))
    started = time.monotonic()
    part = GoReleases(tmp_path / "part", "HEAD")
    assert part.promised("cart/cart.go", "Total") is None and part.unknown == "git could not read the files of a release"
    assert time.monotonic() - started < 15


def test_a_file_without_a_module(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "example.com/shop", ("v1.0.0",), "shop/")
    _commit(repo, "a.go", "package a\n\nfunc A() {}\n")
    assert GoReleases(repo, "HEAD").promised("a.go", "A") is False


def test_git_is_asked_once_however_many_definitions_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, asked = _repo(tmp_path, "example.com/shop", ("v1.0.0",)), []
    monkeypatch.setattr(go_release, "git", lambda *args, ask=go_release.git, **more: asked.append(args) or ask(*args, **more))
    releases = GoReleases(repo, "HEAD")
    releases.promised("cart/cart.go", "Total")
    first = len(asked)
    for i in range(50):
        releases.promised("cart/cart.go", f"Other{i}")
    assert 0 < first < 10 and len(asked) <= first + 1  # once more: whether the clone is cut off


_GO = 'package main\n\nimport "example.com/shop{}"\n\nfunc main() {{}}\n'
#: what a module has beside its packages `api`, `cart` and that of its first folder -> of which of them its releases promise the names
OFFERED = {
    "a program": ({"cmd/shop/main.go": _GO.format("/cart")}, set()),
    "a program in its first folder": ({"shop.go": _GO.format("/cart")}, set()),
    "one that says how it is installed": (
        {"main/main.go": _GO.format(""), "README.md": "    go install example.com/shop/main@latest\n"},
        set(),
    ),
    "one of whose releases a badge tells": (
        {"cmd/shop/main.go": _GO.format(""), "README.md": "![](https://img.shields.io/example.com/shop)\n"},
        set(),
    ),
    "one whose settings name it": (
        {"cmd/shop/main.go": _GO.format(""), ".golangci.yml": 'prefixes: "example.com/shop"\npaths:\n  - "example.com/shop/api"\n'},
        set(),
    ),
    "one that shows a package": ({"cmd/shop/main.go": _GO.format(""), "docs/api.md": 'import "example.com/shop/api"\n'}, {"api"}),
    "one with an example of a package": ({"cmd/shop/main.go": _GO.format(""), "examples/one/main.go": _GO.format("/api")}, {"api"}),
    "one that is fetched by its command": (
        {"cmd/shop/main.go": _GO.format(""), "README.md": "    go get example.com/shop/cmd/shop\n"},
        set(),
    ),
    "a library with a program that nobody is told of": ({"hack/gen/main.go": _GO.format("/cart")}, {"api", "cart", ""}),
    "a library": ({}, {"api", "cart", ""}),
    "a library that makes its own code": ({"gen.go": "//go:build ignore\n\n" + _GO.format("/cart")}, {"api", "cart", ""}),
    "a library with a program for itself": ({"internal/gen/main.go": _GO.format("/cart")}, {"api", "cart", ""}),
    "a library with an example": ({"examples/one/main.go": _GO.format("/cart")}, {"api", "cart", ""}),
    "a library that ships a command": (
        {"cmd/shop/main.go": _GO.format(""), "README.md": "$ go get -u example.com/shop@latest\n"},
        {"api", "cart", ""},
    ),
    "one with its page": (
        {"cmd/shop/main.go": _GO.format(""), "README.md": "[docs](https://pkg.go.dev/example.com/shop?tab=doc)\n"},
        {"api", "cart", ""},
    ),
    "one with the page of a package": (
        {"cmd/shop/main.go": _GO.format(""), "README.md": "[docs](https://pkg.go.dev/example.com/shop/api)\n"},
        {"api"},
    ),
    "one whose example takes it": ({"cmd/shop/main.go": _GO.format(""), "_examples/one/main.go": _GO.format("")}, {"api", "cart", ""}),
    "a program beside, in a module of its own": (
        {"cmd/go.mod": "module example.com/shop/cmd\n", "cmd/main.go": _GO.format("/cart")},
        {"api", "cart", ""},
    ),
}
#: in which ways the text of a module says that others import it: a file beside a program below `cmd`, and what it has
SAYS_SO = {
    "all below it": ("README.md", "    go get -u example.com/shop/...\n"),
    "in quotes": ("README.md", '    go get "example.com/shop"\n'),
    "in backticks": ("README.md", "Run `go get example.com/shop@v1`.\n"),
    "in a sentence": ("README.md", "Use go get example.com/shop. Then import it.\n"),
    "by an import": ("README.md", '```go\nimport "example.com/shop"\n```\n'),
    "by an import under a name": ("README.md", '```go\nimport (\n\tshop "example.com/shop"\n)\n```\n'),
    "by a line of a go.mod": ("README.md", "    require example.com/shop v1.0.0\n"),
    "by a line of a longer one": ("README.md", "require (\n\texample.com/shop v1.0.0\n)\n"),
    "by a badge": ("README.md", "[![doc](https://pkg.go.dev/badge/example.com/shop.svg)](https://example.com)\n"),
    "README.markdown": ("README.markdown", "    go get example.com/shop\n"),
    "README": ("README", "    go get example.com/shop\n"),
    "README.MD": ("README.MD", "    go get example.com/shop\n"),
    "README.org": ("README.org", "    go get example.com/shop\n"),
    "the comment of its package": ("doc.go", '// Package shop sells.\n//\n//\timport "example.com/shop"\npackage shop\n'),
    "a comment of several lines": ("doc.go", '/*\nPackage shop sells.\n\n\timport "example.com/shop"\n*/\npackage shop\n'),
    "an example among the tests": (
        "total_test.go",
        'package shop_test\n\nimport "example.com/shop"\n\nfunc ExampleTotal() { shop.Total() }\n',
    ),
}


@pytest.mark.parametrize("module", ["example.com/shop", "example.com/shop/v2"])
@pytest.mark.parametrize("name", SAYS_SO)
def test_a_library_that_ships_a_command_says_so(tmp_path: Path, name: str, module: str) -> None:
    """Under its path as it is now, or still as it was in its first version."""
    path, text = SAYS_SO[name]
    root = _repo(tmp_path, module, ())
    (root / "README.md").unlink()
    (root / "lib.go").write_text("package shop\n\nfunc Total() {}\n")
    (root / path).write_text(text.replace("example.com/shop", module) if path.endswith(".go") else text)
    for command in (["add", "-A"], ["commit", "-qm", "two"], ["tag", f"v{2 if module.endswith('2') else 1}.0.0"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=root, check=True)
    releases = GoReleases(root, "HEAD")
    assert releases.promised("cart/cart.go", "Total") and releases.promised("lib.go", "Total")


def test_an_import_of_its_own_code_says_nothing(tmp_path: Path) -> None:
    """One line of code, in a file and in a test of a program."""
    root = _repo(tmp_path, "example.com/shop", ())
    (root / "README.md").unlink()
    for path in ("api/api.go", "cart/cart_test.go"):
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(f'package {path[:4].rstrip("/")}\n\nimport "example.com/shop/cart"\n\nvar _ = cart.Total\n')
    for command in (["add", "-A"], ["commit", "-qm", "two"], ["tag", "v1.0.0"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=root, check=True)
    assert GoReleases(root, "HEAD").promised("cart/cart.go", "Total") is False


@pytest.mark.parametrize("name", OFFERED)
def test_a_program_promises_only_the_packages_that_it_shows(tmp_path: Path, name: str) -> None:
    beside, offered = OFFERED[name]
    root = _repo(tmp_path, "example.com/shop", ())
    for path in ("README.md", "cmd/shop/main.go"):
        (root / path).unlink()
    own = {"api/api.go": "package api\n\nfunc Total() {}\n", "lib.go": "package shop\n\nfunc Total() {}\n"}
    if "shop.go" in beside:
        del own["lib.go"]
    for path, text in (own | beside).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for command in (["add", "-A"], ["commit", "-qm", "two"], ["tag", "v1.0.0"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *command], cwd=root, check=True)
    releases = GoReleases(root, "HEAD")
    files = {"api": "api/api.go", "cart": "cart/cart.go", "": "lib.go"}
    assert {folder for folder, path in files.items() if (root / path).exists() and releases.promised(path, "Total")} == offered
