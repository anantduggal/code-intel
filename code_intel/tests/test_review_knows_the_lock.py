"""Many libraries let git ignore their Cargo.lock. It lies in the user's folder, and says to a build which version of another crate it has: a review, which
takes its files from git, reads it there, too (``snapshot.lent_locks``), as far as it fits what the side under review asks for."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.review import kept_answer, snapshot
from code_intel.review.engine import review
from code_intel.review.model import Report
from code_intel.review.snapshot import SnapshotBuilder, resolve_ref, review_cache
from code_intel.tests.conftest import GitRepo
from pipeline.languages.rust_cargo import LENT_LOCKS, Cargo
from pipeline.languages.rust_own_methods import OwnMethods
from pipeline.languages.rust_requirements import fits, is_asked_for
from pipeline.what_was_read import Reads

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
IMPL = "impl Status for wire::Reply {\n    fn status(&self) -> u16 {\n        200\n    }\n}\n"
TRAIT = "pub trait Status {\n    fn status(&self) -> u16;\n}\n"
FILES = {
    ".gitignore": "Cargo.lock\n",
    "src/lib.rs": "pub mod core;\npub mod pay;\n",
    "src/core.rs": TRAIT + IMPL,
    "src/pay.rs": "use crate::core::Status;\n\npub fn pay(reply: &wire::Reply) -> u16 {\n    reply.status()\n}\n",
}
#: How sure the link from `pay` to our `status` is: the crate's own goes before it, it has none, or nobody can say.
ITS_OWN, OURS, NOT_KNOWN = None, 0.8, 0.6
KNOWN = {"0.1.4": OURS, "0.3.2": ITS_OWN}


def _cargo(asked: str) -> str:
    return f'[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nwire = {asked}\n'


def _lock(version: str) -> str:
    return (
        f'version = 4\n[[package]]\nname = "shop"\nversion = "0.1.0"\ndependencies = ["wire"]\n'
        f'[[package]]\nname = "wire"\nversion = "{version}"\nsource = "{CRATES_IO}"\n'
    )


#: A package of the repository in a lock.
LOCKED = '[[package]]\nname = "{0}"\nversion = "0.1.0"\n{1}'
#: A crate that has `wire`, too, and hands its `Reply` on.
USES = f'[[package]]\nname = "uses"\nversion = "3.0.0"\nsource = "{CRATES_IO}"\ndependencies = ["wire"]\n'


@pytest.fixture
def shop(git_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The crate `wire` as cargo keeps it, whose `Reply` has a `status` of its own from 0.3 on, and a project that gives it one by a trait."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    for version, own in (("0.1.4", "code"), ("0.3.2", "status")):
        folder = tmp_path / f"home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-{version}"
        (folder / "src").mkdir(parents=True)
        (folder / "Cargo.toml").write_text(f'[package]\nname = "wire"\nversion = "{version}"\n')
        (folder / "src/lib.rs").write_text(f"pub struct Reply;\nimpl Reply {{\n    pub fn {own}(&self) -> u16 {{\n        1\n    }}\n}}\n")
    folder = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/uses-3.0.0"
    (folder / "src").mkdir(parents=True)
    (folder / "Cargo.toml").write_text('[package]\nname = "uses"\nversion = "3.0.0"\n[dependencies]\nwire = ">=0.3"\n')
    (folder / "src/lib.rs").write_text("pub use wire::Reply;\n")

    def make(*commits: dict[str, str]):
        repo = git_repo("shop")
        for changed in commits:
            for name, text in (FILES | changed if changed is commits[0] else changed).items():
                repo.write(name, text)
            repo.commit("one")
        return repo

    return make


def _link(graph: KnowledgeGraph) -> float | None:
    found = [e.confidence for e in graph.iter_edges() if e.type == EdgeType.CALLS and "pay.rs" in e.source_id and "core.rs" in e.target_id]
    return found[0] if found else None


def _of_commit(repo, ref: str = "HEAD", said: list[str] | None = None) -> float | None:
    with SnapshotBuilder(repo.path, cache_dir=review_cache(repo.path), log=(said if said is not None else []).append) as builder:
        return _link(builder.at(ref).graph)


@pytest.mark.parametrize(
    ("asked", "locked", "sure"),
    [
        ('"0.1"', "0.1.4", OURS),
        ('"0.3"', "0.3.2", ITS_OWN),
        ('"0.1"', "0.3.2", NOT_KNOWN),
        ('{ git = "https://example.org/wire" }', "0.3.2", NOT_KNOWN),
        ('{ version = "0.3", registry = "corp" }', "0.3.2", NOT_KNOWN),
    ],
)
def test_a_review_of_a_commit_knows_what_a_build_knows(shop, tmp_path: Path, asked: str, locked: str, sure: float | None) -> None:
    """One of another branch, which does not fit, is worth nothing to a commit. A build has its own folder, and takes the lock there at its word; the review
    takes no graph from it that rests on that."""
    repo = shop({"Cargo.toml": _cargo(asked)})
    assert _of_commit(repo) == NOT_KNOWN
    repo.write("Cargo.lock", _lock(locked))
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path)]).exit_code == 0
    assert _link(load_graph(repo.path / ".code-intel")) == KNOWN[locked]
    assert _of_commit(repo) == sure


@pytest.mark.parametrize("copied", [False, True], ids=["in their folder", "in a copy"])
@pytest.mark.parametrize(("asked", "sure"), [('"0.3"', ITS_OWN), ('"0.1"', NOT_KNOWN)])
def test_open_edits_are_judged_by_the_rule_of_the_commit(shop, asked: str, sure: float | None, copied: bool) -> None:
    """After a change of the branch the lock can be of the other one here, too. The file with the call is edited, so it is read anew."""
    repo = shop({"Cargo.toml": _cargo(asked)})
    repo.write("Cargo.lock", _lock("0.3.2"))
    repo.write("src/pay.rs", FILES["src/pay.rs"] + "pub fn more() {}\n")
    with SnapshotBuilder(repo.path) as builder:
        if copied:
            builder.keep_open_files()
        before, after, _seconds = builder.pair("HEAD", "WORKTREE")
    assert [_link(side.graph) for side in (before, after)] == [sure, sure]


def test_a_lock_of_the_commit_is_taken_at_its_word(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.1"'), ".gitignore": "", "Cargo.lock": _lock("0.3.2")})
    assert _of_commit(repo) == ITS_OWN


@pytest.mark.parametrize(
    ("asked", "of_tool", "of_base", "sure"),
    [
        (">=0.1", 'dependencies = ["wire"]\n', 'dependencies = ["wire"]\n', NOT_KNOWN),
        ("0.1", None, "", NOT_KNOWN),
        (">=0.3", None, "", ITS_OWN),
    ],
    ids=["it gets another one", "the lock is from before base asked", "base asks for what uses has"],
)
def test_what_each_package_of_the_workspace_asks_for(shop, asked: str, of_tool: str | None, of_base: str, sure: float | None) -> None:
    """`shop` names the type by `wire` as `base` hands it on, and asks for no `wire` itself. `tool` asks for an older one. A crate `uses` has 0.3.2, too."""
    member = '[package]\nname = "{0}"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\n{1}\n'
    tool = {"tool/Cargo.toml": member.format("tool", 'wire = "0.1"'), "tool/src/lib.rs": ""} if of_tool else {}
    repo = shop(
        {
            "Cargo.toml": f"[workspace]\nmembers = {['base', *(['tool'] if tool else [])]}\n"
            + member.format("shop", 'base = { path = "base" }\nuses = "3"'),
            "src/core.rs": FILES["src/core.rs"].replace("wire::", "base::"),
            "src/pay.rs": FILES["src/pay.rs"].replace("wire::", "base::"),
            "base/Cargo.toml": member.format("base", f'wire = "{asked}"'),
            "base/src/lib.rs": "pub use wire::Reply;\n",
            **tool,
        }
    )
    own = '[[package]]\nname = "{0}"\nversion = "0.1.0"\n{1}'
    lock = _lock("0.3.2").replace('dependencies = ["wire"]\n', 'dependencies = ["base", "uses"]\n') + own.format("base", of_base) + USES
    repo.write("Cargo.lock", lock + (own.format("tool", of_tool) if of_tool else ""))
    assert _of_commit(repo) == sure


#: A package of the repository, `tool`, that `shop` needs or that is a member beside it: what the Cargo.toml of `shop` says of it, where it lies, its own
#: Cargo.toml, whether the lock has it, and whether that lock counts. What cargo 1.100 says to `cargo metadata --locked`: "no" where it refuses.
TOOL = '[package]\nname = "{0}"\nversion = "{1}"\nedition = "2021"\n'
NEEDS, MEMBER = 'tool = {{ path = "tool"{0} }}\n', '[workspace]\nmembers = ["{0}"]\n'
HERE = {
    "a member that is there": (MEMBER.format("tool"), "tool", TOOL.format("tool", "0.1.0"), True, ITS_OWN),
    "a new member that asks for nothing": (MEMBER.format("tool"), "tool", TOOL.format("tool", "0.1.0"), False, NOT_KNOWN),
    "a new member by a pattern": (MEMBER.format("crates/*"), "crates/tool", TOOL.format("tool", "0.1.0"), False, NOT_KNOWN),
    "a new member some folders down": (
        MEMBER.format("./crates/**/tool"),
        "crates/a/b/tool",
        TOOL.format("tool", "0.1.0"),
        False,
        NOT_KNOWN,
    ),
    "a member at the top by a pattern": (MEMBER.format("**/tool"), "tool", TOOL.format("tool", "0.1.0"), True, ITS_OWN),
    "a new member at the top by a pattern": (MEMBER.format("**/tool"), "tool", TOOL.format("tool", "0.1.0"), False, NOT_KNOWN),
    "left out of a pattern": (
        MEMBER.format("crates/*") + 'exclude = ["crates/tool"]\n',
        "crates/tool",
        TOOL.format("tool", "0.1.0"),
        False,
        ITS_OWN,
    ),
    "needed by its path": (NEEDS.format(""), "tool", TOOL.format("tool", "0.1.0"), True, ITS_OWN),
    "newly needed by its path": (NEEDS.format(""), "tool", TOOL.format("tool", "0.1.0"), False, NOT_KNOWN),
    "needed in the version that it has": (NEEDS.format(', version = "0.1"'), "tool", TOOL.format("tool", "0.1.0"), True, ITS_OWN),
    "needed in another version": (NEEDS.format(', version = "9"'), "tool", TOOL.format("tool", "0.1.0"), True, NOT_KNOWN),
    "needed, and it has another version since": (NEEDS.format(""), "tool", TOOL.format("tool", "0.2.0"), True, NOT_KNOWN),
    "needed by another name than the lock's": (
        NEEDS.format("").replace("tool =", "other ="),
        "tool",
        TOOL.format("tool", "0.1.0"),
        True,
        NOT_KNOWN,
    ),
    "a member that has another version since": (MEMBER.format("tool"), "tool", TOOL.format("tool", "0.2.0"), True, NOT_KNOWN),
    "needed under a name that it has not": (NEEDS.format(""), "tool", TOOL.format("other", "0.1.0"), True, NOT_KNOWN),
}


@pytest.mark.parametrize(("says", "folder", "tool", "is_locked", "sure"), HERE.values(), ids=HERE)
def test_a_lock_that_lacks_a_package_of_the_repository(
    shop, says: str, folder: str, tool: str, is_locked: bool, sure: float | None
) -> None:
    """cargo would write such a lock anew, or build nothing at all."""
    cargo = says + _cargo('"0.3"') if says.startswith("[workspace]") else _cargo('"0.3"') + says
    repo = shop({"Cargo.toml": cargo, f"{folder}/Cargo.toml": tool, f"{folder}/src/lib.rs": ""})
    repo.write("Cargo.lock", _lock("0.3.2") + ('[[package]]\nname = "tool"\nversion = "0.1.0"\n' if is_locked else ""))
    assert _of_commit(repo) == sure


def test_a_version_that_a_package_has_of_its_workspace(shop) -> None:
    tool = '[package]\nname = "tool"\nversion.workspace = true\n'
    for asked, sure in (("2", ITS_OWN), ("1", NOT_KNOWN)):
        root = '[workspace]\nmembers = ["tool"]\n[workspace.package]\nversion = "2.1.0"\n' + _cargo('"0.3"')
        repo = shop({"Cargo.toml": root + NEEDS.format(f', version = "{asked}"'), "tool/Cargo.toml": tool, "tool/src/lib.rs": ""})
        repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "2.1.0"\n')
        assert _of_commit(repo) == sure
        shutil.rmtree(repo.path)


def _of_ours(name: str, version: str = "0.1.0") -> str:
    return LOCKED.format(name, "").replace("0.1.0", version)


#: Members of the workspace, and the packages that the lock has beside `shop`; `crates/a` and `crates/a/x` are there.
UNSEEN = {
    "all are here": ('members = ["crates/*"]', "a", ITS_OWN),
    "none of a pattern is here": ('members = ["crates/a", "others/*"]', "a", NOT_KNOWN),
    "a pattern that means the workspace alone": ('members = ["*"]', "", NOT_KNOWN),
    "a set in a pattern": ('members = ["crates/[ab]"]', "a", NOT_KNOWN),
    "a sign that is another name": ('members = ["crates/a", "crates/a/?x"]', "a x", NOT_KNOWN),
    "two of one name": ('members = ["crates/*"]', "a a@0.2.0", NOT_KNOWN),
    "left out": ('members = ["crates/*", "crates/a/*"]\nexclude = ["crates/a/x"]', "a", ITS_OWN),
    "left out, and below one that is named": ('members = ["crates/a", "crates/a/*"]\nexclude = ["crates/a/x"]', "a", NOT_KNOWN),
}


@pytest.mark.parametrize(("workspace", "locked", "sure"), UNSEEN.values(), ids=UNSEEN)
def test_a_member_that_is_not_seen_here(shop, workspace: str, locked: str, sure: float | None) -> None:
    crates = {f"{folder}/Cargo.toml": TOOL.format(folder[-1], "0.1.0") for folder in ("crates/a", "crates/a/x")}
    repo = shop({"Cargo.toml": f"[workspace]\n{workspace}\n" + _cargo('"0.3"'), **crates})
    repo.write("Cargo.lock", _lock("0.3.2") + "".join(_of_ours(*name.split("@")) for name in locked.split()))
    assert _of_commit(repo) == sure


#: Where another repository or a link lies, and what the workspace names.
ELSEWHERE = {
    "a member": ("crates/sub", "crates/*", NOT_KNOWN),
    "above a member": ("libs", "*/a", NOT_KNOWN),
    "below a member": ("crates/a/vendor", "crates/*", ITS_OWN),
    "beside": ("docs/theme", "crates/*", ITS_OWN),
}


@pytest.mark.parametrize("is_open", [False, True], ids=["a commit", "open edits"])
@pytest.mark.parametrize("is_link", [False, True], ids=["a submodule", "a link"])
@pytest.mark.parametrize(("place", "members", "sure"), ELSEWHERE.values(), ids=ELSEWHERE)
def test_a_member_that_lies_elsewhere(shop, git_repo, place: str, members: str, sure: float | None, is_link: bool, is_open: bool) -> None:
    """What it asks for is not known here, and the lock does not have it. Nor is there a word of the submodule in `.gitmodules`: git goes by its own entry."""
    repo = shop(
        {"Cargo.toml": f'[workspace]\nmembers = ["{members}"]\n' + _cargo('"0.3"'), "crates/a/Cargo.toml": TOOL.format("a", "0.1.0")}
    )
    other = git_repo("other") if is_link else GitRepo(repo.path / place)
    other.write("Cargo.toml", TOOL.format("sub", "0.1.0"))
    other.commit("one")
    if is_link:
        (repo.path / place).parent.mkdir(parents=True, exist_ok=True)
        (repo.path / place).symlink_to(other.path)
    repo.write("src/pay.rs", FILES["src/pay.rs"] + "pub fn more() {}\n")
    if not is_open:
        repo.commit("two")
    repo.write("Cargo.lock", _lock("0.3.2") + LOCKED.format("a", ""))
    with SnapshotBuilder(repo.path) as builder:
        assert _link(builder.at("WORKTREE" if is_open else "HEAD").graph) == sure


@pytest.mark.parametrize(
    ("place", "sure"),
    [("crates/b/Cargo.toml", NOT_KNOWN), (".cargo/config.toml", NOT_KNOWN), (".cargo", NOT_KNOWN), ("crates/a/README.md", ITS_OWN)],
)
def test_a_link_where_cargo_reads(shop, place: str, sure: float | None) -> None:
    """A review follows none, and it can lead out of the repository. The lock does not say what cargo finds there."""
    repo = shop({"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n' + _cargo('"0.3"'), "crates/a/Cargo.toml": TOOL.format("a", "0.1.0")})
    (repo.path / place).parent.mkdir(parents=True, exist_ok=True)
    (repo.path / place).symlink_to(repo.path.parent)
    repo.commit("two")
    repo.write("Cargo.lock", _lock("0.3.2") + LOCKED.format("a", ""))
    assert _of_commit(repo) == sure


@pytest.mark.parametrize("comes", [True, False], ids=["comes", "goes"])
@pytest.mark.parametrize("after", ["HEAD", "WORKTREE"])
def test_a_change_of_a_submodule_alone(shop, comes: bool, after: str) -> None:
    """The second side starts from the graph of the first, and the file with the call is the same in both."""
    repo = shop({"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n' + _cargo('"0.3"'), "crates/a/Cargo.toml": TOOL.format("a", "0.1.0")})
    repo.write("Cargo.lock", _lock("0.3.2") + LOCKED.format("a", ""))
    place = repo.path / "crates/sub"
    other = GitRepo(place)
    other.write("Cargo.toml", TOOL.format("sub", "0.1.0"))
    other.commit("one")
    if not comes:
        repo.commit("with it")
        shutil.rmtree(place)
    if after == "HEAD":
        repo.commit("two")
    with SnapshotBuilder(repo.path) as builder:
        before, now, _seconds = builder.pair("HEAD~1" if after == "HEAD" else "HEAD", after)
    assert [_link(side.graph) for side in (before, now)] == [ITS_OWN, NOT_KNOWN][:: 1 if comes else -1]


@pytest.mark.parametrize("version", ["0.1.0", "0.5.0"])
@pytest.mark.parametrize("member", ["crates/x", "crates/a"], ids=["a member has its name", "it was a member"])
def test_a_package_that_is_left_out_has_another_lock(shop, tmp_path: Path, member: str, version: str) -> None:
    """Its name can stand in the lock of the workspace all the same."""
    asks = '[dependencies]\nwire = ">=0.1"\n'
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nexclude = ["tools"]\n' + _cargo('"0.3"'),
        f"{member}/Cargo.toml": TOOL.format(member[-1], "0.1.0") + asks,
        "tools/x/Cargo.toml": TOOL.format("x", version) + asks,
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    has = 'dependencies = ["wire"]\n'
    lock = _lock("0.3.2") + "".join(LOCKED.format(name, has) for name in sorted({member[-1], "x"}))
    lent = LENT_LOCKS.set({tmp_path / "Cargo.lock": lock})
    try:
        own = OwnMethods(Cargo(tmp_path, print), lambda *_: None, Reads())
        known = {folder: own._crate("wire", folder, {"wire": "wire"}) is not None for folder in ("", member, "tools/x")}
    finally:
        LENT_LOCKS.reset(lent)
    assert known == {"": True, member: True, "tools/x": False}


@pytest.mark.parametrize(("own", "sure"), [("0.1.0", ITS_OWN), ("0.0.9", NOT_KNOWN)])
def test_a_lock_from_before_the_project_had_another_version(shop, own: str, sure: float | None) -> None:
    """cargo chooses anew for a package that has another version since. Of two that fit, `wire = ">=0.1"`, it can take the other one."""
    repo = shop({"Cargo.toml": _cargo('">=0.1"')})
    lock = _lock("0.3.2").replace('["wire"]', '["wire 0.3.2"]').replace('version = "0.1.0"', f'version = "{own}"')
    repo.write("Cargo.lock", lock + f'[[package]]\nname = "wire"\nversion = "0.1.4"\nsource = "{CRATES_IO}"\n')
    assert _of_commit(repo) == sure


def test_a_package_that_says_no_version(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.3"') + NEEDS.format(', version = "0"'), "tool/Cargo.toml": '[package]\nname = "tool"\n'})
    repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "0.0.0"\n')
    assert _of_commit(repo) == ITS_OWN


@pytest.mark.parametrize(
    ("written", "sure"),
    [
        ("", ITS_OWN),
        ("version = 3\n", ITS_OWN),
        ("version = 4\n", ITS_OWN),
        *((f"version = {n}\n", NOT_KNOWN) for n in ("1", "5", "999", '"4"')),
    ],
)
def test_the_format_of_the_lock(shop, written: str, sure: float | None) -> None:
    """cargo 1.100 fails to parse any other."""
    repo = shop({"Cargo.toml": _cargo('"0.3"')})
    repo.write("Cargo.lock", _lock("0.3.2").replace("version = 4\n", written, 1))
    assert _of_commit(repo) == sure


@pytest.mark.parametrize(
    "written",
    [
        'package = ["wire"]\n',
        "package = 3\n",
        _lock("0.3.2").replace('dependencies = ["wire"]', "dependencies = 3"),
        "version = 4\n[[package",
        "",
    ],
    ids=["no table", "a number", "a number of dependencies", "the half of it", "nothing"],
)
@pytest.mark.parametrize("is_in_git", [False, True], ids=["ignored", "in git"])
def test_a_lock_that_is_damaged_says_nothing(shop, written: str, is_in_git: bool) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.3"'), **({".gitignore": "", "Cargo.lock": written} if is_in_git else {})})
    repo.write("Cargo.lock", written)
    assert _of_commit(repo) == _of_commit(repo, "WORKTREE") == NOT_KNOWN


#: What each of many crates in one repository says beside its name.
MANY = {
    "crates": ("", ""),
    "workspaces": ('[workspace]\nmembers = ["crates/*"]\n', ""),
    "crates that need one by a path": ("", 'core = { path = "../../core" }\n'),
}


@pytest.mark.parametrize("is_lent", [True, False], ids=["ignored", "in git"])
@pytest.mark.parametrize(("workspace", "needs"), MANY.values(), ids=MANY)
def test_a_lock_more_costs_the_same_however_many_there_are(shop, tmp_path: Path, workspace: str, needs: str, is_lent: bool) -> None:
    """Many examples can have a lock each. Counted are the calls of functions, not the time."""

    def calls(many: int) -> int:
        root, locks, count = tmp_path / str(many), {}, 0
        for n in range(many):
            files = {
                f"examples/{n}/Cargo.toml": workspace + _cargo('"0.3"') + needs,
                f"examples/{n}/crates/a/Cargo.toml": TOOL.format("a", "0.1.0"),
                f"examples/{n}/Cargo.lock": _lock("0.3.2")
                + LOCKED.format("core", "") * bool(needs)
                + LOCKED.format("a", "") * bool(workspace),
                "core/Cargo.toml": TOOL.format("core", "0.1.0"),
            }
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            locks[root / f"examples/{n}/Cargo.lock"] = files[f"examples/{n}/Cargo.lock"]

        def counts(_frame: object, event: str, _arg: object) -> None:
            nonlocal count
            count += event == "call"

        lent = LENT_LOCKS.set(locks if is_lent else {})
        try:
            own = OwnMethods(Cargo(root, print), lambda *_: None, Reads())
            sys.setprofile(counts)
            assert all(own._lock_of(f"examples/{n}").packages for n in range(many))
        finally:
            sys.setprofile(None)
            LENT_LOCKS.reset(lent)
        return count

    ten, twenty, forty = calls(10), calls(20), calls(40)
    assert forty - twenty == pytest.approx(2 * (twenty - ten), rel=0.05)


#: Where `tool` lies, what the Cargo.toml of the workspace says of it, and what `shop` needs by a path.
ASKERS = {
    "a member that is named, below a folder that is left out": ("crates/tool", 'members = ["crates/tool"]\nexclude = ["crates"]\n', ""),
    "left out, and needed by its path": ("tool", 'exclude = ["tool"]\n', 'tool = { path = "tool" }\n'),
    "left out": ("fuzz", 'exclude = ["fuzz"]\n', ""),
    "a member by a pattern": ("crates/tool", 'members = ["./crates/**/tool"]\n', ""),
    "a fixture": ("tests/tool", "", ""),
}


@pytest.mark.parametrize(("folder", "workspace", "needs"), ASKERS.values(), ids=ASKERS)
@pytest.mark.parametrize(("asked", "sure"), [("0.1", NOT_KNOWN), ("0.3", ITS_OWN)])
def test_a_package_below_the_workspace_asks_for_another_version(
    shop, folder: str, workspace: str, needs: str, asked: str, sure: float | None
) -> None:
    """`tool` asks for something else since. Nobody goes by cargo's rules for who is a member: each package counts that would read this lock."""
    tool = f'[package]\nname = "tool"\nversion = "0.1.0"\n[dependencies]\nwire = "{asked}"\n'
    repo = shop(
        {
            "Cargo.toml": f"[workspace]\n{workspace}{_cargo(chr(34) + '0.3' + chr(34))}{needs}",
            f"{folder}/Cargo.toml": tool,
            f"{folder}/src/lib.rs": "",
        }
    )
    is_built_with_it = "members" in workspace or needs
    repo.write("Cargo.lock", _lock("0.3.2") + (LOCKED.format("tool", 'dependencies = ["wire"]\n') if is_built_with_it else ""))
    assert _of_commit(repo) == sure


@pytest.mark.parametrize(("asked", "sure"), [("0.1", NOT_KNOWN), ("0.3", ITS_OWN)])
def test_a_package_beside_the_folder_of_the_lock_asks_too(shop, asked: str, sure: float | None) -> None:
    """`rust/` needs `../tool`: cargo locks in rust/Cargo.lock what both ask for."""
    inside = {f"rust/{name}": text for name, text in FILES.items() if name.startswith("src/")}
    tool = f'[package]\nname = "tool"\nversion = "0.1.0"\n[dependencies]\nwire = "{asked}"\n'
    cargo = _cargo('"0.3"') + 'tool = { path = "../tool" }\n'
    repo = shop({**inside, "rust/Cargo.toml": cargo, "tool/Cargo.toml": tool, "tool/src/lib.rs": ""})
    repo.write("rust/Cargo.lock", _lock("0.3.2") + LOCKED.format("tool", 'dependencies = ["wire"]\n'))
    assert _of_commit(repo) == sure


def test_a_package_that_the_lock_does_not_have_is_built_with_another(shop) -> None:
    """`fuzz` is left out of the workspace, and cargo would write it a lock of its own, with the newest `wire`."""
    inside = {f"fuzz/{name}": text for name, text in FILES.items() if name.startswith("src/")}
    app = '[package]\nname = "app"\nversion = "0.1.0"\n[dependencies]\nwire = "0.3"\n[workspace]\nexclude = ["fuzz"]\n'
    repo = shop({**inside, "Cargo.toml": app, "src/lib.rs": "", "fuzz/Cargo.toml": _cargo('"0.3"')})
    repo.write("Cargo.lock", _lock("0.3.2").replace('name = "shop"', 'name = "app"'))
    assert _of_commit(repo) == NOT_KNOWN


WIRE, USED = 'wire = { version = "0.3"%s }', 'wire = "0.3"\nuses = { version = "3"%s }'


@pytest.mark.parametrize(
    ("asks", "sure"),
    [
        (WIRE % "", ITS_OWN),
        (WIRE % ', features = ["far"]', NOT_KNOWN),
        (WIRE % ', features = ["all"]', NOT_KNOWN),
        (USED % "", ITS_OWN),
        (USED % ', features = ["on"]', NOT_KNOWN),
        (WIRE % "" + '\n[features]\nnet = ["wire/far"]', NOT_KNOWN),
    ],
    ids=[
        "nobody asks for it",
        "it is asked for",
        "it is asked for by another one",
        "no crate asks for it",
        "a crate asks for it",
        "a feature of tool asks for it",
    ],
)
def test_a_feature_that_needs_a_crate_which_the_lock_lacks(shop, tmp_path: Path, asks: str, sure: float | None) -> None:
    """`tool` turned it on after the lock was written. `wire` has a `status` only without it."""
    folder = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-0.3.2"
    code = (folder / "src/lib.rs").read_text().replace("    pub fn", '    #[cfg(not(feature = "far"))]\n    pub fn')
    (folder / "src/lib.rs").write_text(code)
    more = '[features]\nfar = ["dep:extra"]\nall = ["far"]\n[dependencies]\nextra = { version = "1", optional = true }\n'
    (folder / "Cargo.toml").write_text((folder / "Cargo.toml").read_text() + more)
    uses = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/uses-3.0.0/Cargo.toml"
    uses.write_text(uses.read_text() + '[features]\non = ["wire/far"]\n')
    tool = f'[package]\nname = "tool"\nversion = "0.1.0"\n[dependencies]\n{asks}\n'
    repo = shop({"Cargo.toml": '[workspace]\nmembers = ["tool"]\n' + _cargo('"0.3"'), "tool/Cargo.toml": tool, "tool/src/lib.rs": ""})
    repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "0.1.0"\ndependencies = ["uses", "wire"]\n' + USES)
    assert _of_commit(repo) == sure


@pytest.mark.parametrize(
    ("asks", "sure"),
    [('uses = "3"', ITS_OWN), ('uses = "3.1"', NOT_KNOWN), ('uses = "3"\nnewer = "1"', NOT_KNOWN)],
    ids=["the lock has all", "a later version of a crate", "one more crate"],
)
@pytest.mark.parametrize("by_member", [False, True], ids=["by the package", "by another member"])
def test_a_lock_that_lacks_something_says_nothing(shop, asks: str, sure: float | None, by_member: bool) -> None:
    """What is asked for since can need a later `wire`, and then cargo gives it to all."""
    tool = f'[package]\nname = "tool"\nversion = "0.1.0"\n[dependencies]\n{asks if by_member else ""}\n'
    cargo = '[workspace]\nmembers = ["tool"]\n' + _cargo('"0.3"') + ("" if by_member else asks)
    repo = shop({"Cargo.toml": cargo, "tool/Cargo.toml": tool, "tool/src/lib.rs": ""})
    repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "0.1.0"\n' + USES)
    assert _of_commit(repo) == sure


def test_a_crate_that_gets_two_versions_of_another(shop, tmp_path: Path) -> None:
    """`uses` hands a feature on to both."""
    uses = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/uses-3.0.0/Cargo.toml"
    both = 'wire = { version = "0.3", optional = true }\nold = { package = "wire", version = "0.1", optional = true }\n'
    uses.write_text(f'[package]\nname = "uses"\nversion = "3.0.0"\n[features]\ndefault = ["wire/far", "old/far"]\n[dependencies]\n{both}')
    repo = shop({"Cargo.toml": _cargo('"0.3"') + 'uses = "3"\n'})
    older = f'[[package]]\nname = "wire"\nversion = "0.1.4"\nsource = "{CRATES_IO}"\n'
    of_two = USES.replace('["wire"]', '["wire 0.1.4", "wire 0.3.2"]') + older
    repo.write("Cargo.lock", _lock("0.3.2").replace('["wire"]', '["uses", "wire 0.3.2"]') + of_two)
    assert _of_commit(repo) == ITS_OWN


@pytest.mark.parametrize(
    ("table", "more", "sure"),
    [
        ("dependencies", "", NOT_KNOWN),
        ("build-dependencies", "", NOT_KNOWN),
        ("target.'cfg(windows)'.dependencies", "", ITS_OWN),
        ("dependencies", "optional = true\n", ITS_OWN),
    ],
    ids=["for each system", "for the build", "for another system", "for who wants it"],
)
def test_a_crate_whose_source_is_not_here(shop, table: str, more: str, sure: float | None) -> None:
    """What its features need nobody can say. A project that is built here has it, unless it is for another system or a feature brings it."""
    repo = shop({"Cargo.toml": _cargo('"0.3"') + f'[{table}.absent]\nversion = "1"\nfeatures = ["on"]\n{more}'})
    absent = f'[[package]]\nname = "absent"\nversion = "1.0.0"\nsource = "{CRATES_IO}"\ndependencies = ["wire"]\n'
    repo.write("Cargo.lock", _lock("0.3.2").replace('["wire"]', '["absent", "wire"]') + absent)
    assert _of_commit(repo) == sure


def test_a_crate_that_the_workspace_names_otherwise(shop) -> None:
    """Its source is not here."""
    tool = '[package]\nname = "tool"\nversion = "0.1.0"\n[dependencies]\nother = { workspace = true, features = ["on"] }\n'
    root = '[workspace]\nmembers = ["tool"]\n[workspace.dependencies]\nother = { package = "absent", version = "1" }\n' + _cargo('"0.3"')
    repo = shop({"Cargo.toml": root, "tool/Cargo.toml": tool, "tool/src/lib.rs": ""})
    absent = f'[[package]]\nname = "absent"\nversion = "1.0.0"\nsource = "{CRATES_IO}"\ndependencies = ["wire"]\n'
    repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "0.1.0"\ndependencies = ["absent"]\n' + absent)
    assert _of_commit(repo) == NOT_KNOWN


FORK = "git+https://example.org/of/fork#0123456789abcdef"


@pytest.mark.parametrize("is_a_fork", [True, False], ids=["a fork", "a folder"])
def test_a_patch_that_is_gone_by_now(shop, tmp_path: Path, is_a_fork: bool) -> None:
    """`uses` hands a `wire` on that a `[patch]` had put there, or gets another crate from a folder. Nobody names that any more, and cargo takes the one of
    crates.io again."""
    shutil.copytree(
        tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-0.3.2", tmp_path / "home/git/checkouts/fork-1/0123456"
    )
    named = {name: FILES[name].replace("wire::", "uses::") for name in ("src/core.rs", "src/pay.rs")}
    repo = shop({"Cargo.toml": _cargo('"0.3"').replace("wire = ", "uses = ").replace("0.3", "3"), **named})
    lock = _lock("0.3.2").replace('["wire"]', '["uses"]') + USES
    repo.write("Cargo.lock", lock)
    assert _of_commit(repo) == ITS_OWN  # a control
    if is_a_fork:
        lock = lock.replace(f'version = "0.3.2"\nsource = "{CRATES_IO}"\n', f'version = "0.3.2"\nsource = "{FORK}"\n')
    else:
        lock = lock.replace(USES, USES.replace('["wire"]', '["mid", "wire"]')) + '[[package]]\nname = "mid"\nversion = "1.0.0"\n'
    repo.write("Cargo.lock", lock)
    assert _of_commit(repo) == NOT_KNOWN


def test_what_the_workspace_says_goes(shop) -> None:
    """A `path` there begins at the workspace, and a version beside `workspace = true` is a key that cargo does not use."""
    asks = 'base = { workspace = true }\nwire = { workspace = true, version = "0.1" }\n'
    shared = '[workspace]\nmembers = ["base", "crates/tool"]\n[workspace.dependencies]\nbase = { path = "base" }\nwire = "0.3"\n'
    package = '[package]\nname = "{0}"\nversion = "0.1.0"\n[dependencies]\n{1}'
    base = {"base/Cargo.toml": package.format("base", ""), "base/src/lib.rs": ""}
    tool = {"crates/tool/Cargo.toml": package.format("tool", asks), "crates/tool/src/lib.rs": ""}
    repo = shop({"Cargo.toml": shared + _cargo('"0.3"'), **base, **tool})
    repo.write("Cargo.lock", _lock("0.3.2") + LOCKED.format("base", "") + LOCKED.format("tool", 'dependencies = ["base", "wire"]\n'))
    assert _of_commit(repo) == ITS_OWN


def test_another_crate_has_the_version_that_is_asked_for(shop) -> None:
    """`shop` asked for 0.1 when the lock was written, and got it."""
    repo = shop({"Cargo.toml": _cargo('"0.3"') + 'uses = "3"\n'})
    older = f'[[package]]\nname = "wire"\nversion = "0.1.4"\nsource = "{CRATES_IO}"\n'
    lock = _lock("0.3.2").replace('["wire"]', '["uses", "wire 0.1.4"]') + USES.replace('["wire"]', '["wire 0.3.2"]') + older
    repo.write("Cargo.lock", lock)
    assert _of_commit(repo) == NOT_KNOWN


NEWLY = 'newer = "1"\n'


@pytest.mark.parametrize(
    ("folder", "asks"),
    [
        ("tool", f"[dev_dependencies]\n{NEWLY}"),
        ("tool", f"[target.'cfg(unix)'.build_dependencies]\n{NEWLY}"),
        ("tool", f"[dependencies]\n<<<<<<< HEAD\n{NEWLY}"),
        ("tool", "[dependencies]\nnewer = 1\n"),
        ("beside", f'workspace = "../rust"\n[dependencies]\n{NEWLY}'),
        ("tool", None),
    ],
    ids=[
        "an old spelling",
        "an old spelling for a system",
        "marks of a merge",
        "no requirement",
        "a member that names its workspace",
        "a member that is not in the commit",
    ],
)
def test_a_wish_that_is_not_read_as_others_are(shop, folder: str, asks: str | None) -> None:
    """The lock lacks `newer`, which can need a later `wire`."""
    inside = {f"rust/{name}": text for name, text in FILES.items() if name.startswith("src/")}
    at = "beside" if folder == "beside" else f"rust/{folder}"
    named = '[package]\nname = "tool"\nversion = "0.1.0"\n'
    members = 'members = ["tool"]\n' if folder == "tool" else ""
    tool = {f"{at}/Cargo.toml": named + asks, f"{at}/src/lib.rs": ""} if asks is not None else {}
    repo = shop({**inside, "rust/Cargo.toml": f"[workspace]\n{members}" + _cargo('"0.3"'), **tool})
    repo.write("rust/Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "tool"\nversion = "0.1.0"\n')
    assert _of_commit(repo) == NOT_KNOWN


def test_a_package_that_only_the_lock_has(shop) -> None:
    """The change adds a package, and cargo has built since: of the side before it the lock says the same of all others."""
    repo = shop({"Cargo.toml": _cargo('"0.3"')})
    repo.write("Cargo.lock", _lock("0.3.2") + '[[package]]\nname = "added"\nversion = "0.1.0"\ndependencies = ["wire"]\n')
    assert _of_commit(repo) == ITS_OWN


PATCH = '[patch.{0}]\n{1} = {{ git = "https://example.org/of/{2}"{3} }}\n'


@pytest.mark.parametrize(
    "more",
    [
        PATCH.format("crates-io", "wire", "fork", ""),
        PATCH.format("crates-io", "of-us", "fork", ', package = "wire"'),
        '[replace]\n"wire:0.3.2" = { git = "https://example.org/of/fork" }\n',
        '[replace]\n"https://example.org/index#wire@0.3.2" = { git = "https://example.org/of/fork" }\n',
    ],
    ids=["a patch", "a patch by another name", "it is replaced", "it is replaced, by its whole name"],
)
@pytest.mark.parametrize("by_way_of", ["wire", "uses"])
def test_what_comes_from_elsewhere_is_not_known(shop, more: str, by_way_of: str) -> None:
    """The lock can be from before. `uses` hands on what the patch changes."""
    asked = _cargo('"0.3"') if by_way_of == "wire" else _cargo('"0.3"').replace("wire", "uses").replace("0.3", "3")
    files = {name: FILES[name].replace("wire::", f"{by_way_of}::") for name in ("src/core.rs", "src/pay.rs")}
    lock = _lock("0.3.2") if by_way_of == "wire" else _lock("0.3.2").replace('["wire"]', '["uses"]', 1) + USES
    repo = shop({"Cargo.toml": asked, **files})
    repo.write("Cargo.lock", lock)
    assert _of_commit(repo) == ITS_OWN
    repo.write("Cargo.toml", asked + more)
    repo.commit("another one")
    assert _of_commit(repo) == NOT_KNOWN


def test_two_requirements_of_one_name(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.1"') + '[dev-dependencies]\nwire = "0.3"\n'})
    repo.write("Cargo.lock", _lock("0.3.2"))  # of another branch: cargo would lock both
    assert _of_commit(repo) == NOT_KNOWN


OF_A_FORK = PATCH.format("crates-io", "wire", "fork", "")


@pytest.mark.parametrize(
    ("file", "more"),
    [
        ("Cargo.toml", OF_A_FORK),
        (".cargo/config.toml", OF_A_FORK),
        (".cargo/config", OF_A_FORK),
        (".cargo/config.toml", 'paths = ["../wire"]\n'),
    ],
)
def test_a_change_that_takes_a_fork_is_judged_by_its_own_words(shop, file: str, more: str) -> None:
    """The fork need not have what the crate has. The lock on the disk is from before, and says nothing of it."""
    cargo = {"Cargo.toml": _cargo('"0.3"')}
    repo = shop(cargo, {file: cargo.get(file, "") + more})
    repo.write("Cargo.lock", _lock("0.3.2"))
    with SnapshotBuilder(repo.path) as builder:
        before, after, _seconds = builder.pair("HEAD~1", "HEAD")
    assert [_link(side.graph) for side in (before, after)] == [ITS_OWN, NOT_KNOWN]


def test_a_crate_beside_its_last_release(shop) -> None:
    """`wire` is a folder outside of the repository, `old` the one of cargo: the lock lists both, and a name is not enough to say which one is meant."""
    asked = _cargo('{ path = "../wire" }') + 'old = { package = "wire", version = "0.3" }\n'
    repo = shop(
        {
            "Cargo.toml": asked,
            "src/core.rs": FILES["src/core.rs"].replace("wire::", "old::"),
            "src/pay.rs": FILES["src/pay.rs"].replace("wire::", "old::"),
        }
    )
    both = f'dependencies = ["wire 0.0.0", "wire 0.3.2 ({CRATES_IO})"]'
    lock = _lock("0.3.2").replace('dependencies = ["wire"]', both) + '[[package]]\nname = "wire"\nversion = "0.0.0"\n'
    repo.write("Cargo.lock", lock)
    assert _of_commit(repo) == NOT_KNOWN


def test_two_versions_in_a_lock_of_the_commit(shop) -> None:
    """As in a build: of a package that names two of one crate nothing is known where the lock has more than one. `wire` is the folder outside here."""
    repo = shop({"Cargo.toml": _cargo('{ path = "../wire" }') + 'old = { package = "wire", version = "0.3" }\n', ".gitignore": ""})
    both = f'dependencies = ["wire 0.0.0", "wire 0.3.2 ({CRATES_IO})"]'
    others = '[[package]]\nname = "wire"\nversion = "0.0.0"\n' + f'[[package]]\nname = "wire"\nversion = "0.1.4"\nsource = "{CRATES_IO}"\n'
    repo.write("Cargo.lock", _lock("0.3.2").replace('dependencies = ["wire"]', both) + others)
    repo.commit("its lock")
    assert _of_commit(repo) == NOT_KNOWN


def test_no_graph_of_a_build_without_the_lock_is_taken(shop) -> None:
    """clone, code-intel build, cargo build, review."""
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"')})
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path)]).exit_code == 0
    assert _of_commit(repo) == NOT_KNOWN
    for locked in ("0.3.2", "0.1.4"):
        repo.write("Cargo.lock", _lock(locked))
        assert _of_commit(repo) == KNOWN[locked]


@pytest.mark.parametrize(
    ("built_with", "sure"),
    [(None, ITS_OWN), ("0.1.4", NOT_KNOWN)],
    ids=["the lock came after the build", "the lock is of another branch"],
)
def test_the_graph_that_pr_hands_over_is_not_that_of_the_commit(shop, built_with: str | None, sure: float | None) -> None:
    """``pr`` has a graph of the code that is open. It read the lock as it was, and at its word."""
    repo = shop({"Cargo.toml": _cargo('"0.3"')}, {"src/other.rs": "pub fn other() {}\n"})
    if built_with is not None:
        repo.write("Cargo.lock", _lock(built_with))
    db = repo.path / ".code-intel/graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db)]).exit_code == 0
    if built_with is None:
        repo.write("Cargo.lock", _lock("0.3.2"))
    with SnapshotBuilder(repo.path, review_cache(repo.path), ready=resolve_graph(db)) as builder:
        _before, after, _seconds = builder.pair("HEAD~1", "HEAD")
    assert _link(after.graph) == sure


def test_a_folder_that_is_called_as_the_lock(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.3"'), ".gitignore": "", "Cargo.lock/notes.txt": "none\n"})
    shutil.rmtree(repo.path / "Cargo.lock")
    (repo.path / "Cargo.lock").write_text(_lock("0.3.2"))
    assert _of_commit(repo) == NOT_KNOWN


def test_a_lock_that_is_a_link_in_git(shop) -> None:
    """The commit has one: what the link leads to is another text in the folder by now."""
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"'), ".gitignore": "", "locks/shop.lock": _lock("0.1.4")})
    (repo.path / "Cargo.lock").symlink_to("locks/shop.lock")
    repo.commit("a link")
    repo.write("locks/shop.lock", _lock("0.3.2"))
    assert _of_commit(repo) == NOT_KNOWN


def test_each_side_has_its_own_requirement(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.1"')}, {"Cargo.toml": _cargo('"0.3"')})
    for locked, sure in (("0.3.2", [NOT_KNOWN, ITS_OWN]), ("0.1.4", [OURS, NOT_KNOWN])):
        repo.write("Cargo.lock", _lock(locked))
        with SnapshotBuilder(repo.path) as builder:
            before, after, _seconds = builder.pair("HEAD~1", "HEAD")
        assert [_link(side.graph) for side in (before, after)] == sure


def test_an_update_sees_that_a_crate_is_gone_where_the_lock_is_in_git(shop, tmp_path: Path) -> None:
    """The call was taken over from the graph before, and what it was judged by with it."""
    repo = shop({"Cargo.toml": _cargo('"0.3"'), ".gitignore": "", "Cargo.lock": _lock("0.3.2"), "src/other.rs": "pub fn other() {}\n"})
    assert _of_commit(repo) == ITS_OWN
    repo.write("src/other.rs", "pub fn other() {}\npub fn more() {}\n")
    repo.commit("an edit elsewhere")
    assert _of_commit(repo) == ITS_OWN
    (tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-0.3.2").rename(tmp_path / "aside")
    assert _of_commit(repo) == NOT_KNOWN


@pytest.mark.parametrize("is_in_git", [False, True], ids=["ignored", "in git"])
def test_the_notes_of_an_update_hold_what_was_asked_of_the_lock(shop, is_in_git: bool) -> None:
    """Also for the calls that it took over. In a review an edit of the lock reads Rust anew in any case, so no link shows that they were lost."""
    more = {"src/lib.rs": "pub mod core;\npub mod other;\npub mod pay;\n", "src/other.rs": "pub fn other() {}\n"}
    repo = shop({"Cargo.toml": _cargo('"0.3"'), **({".gitignore": "", "Cargo.lock": _lock("0.3.2")} if is_in_git else {}), **more})
    repo.write("Cargo.lock", _lock("0.3.2"))
    assert _of_commit(repo) == ITS_OWN
    repo.write("src/other.rs", "pub fn other() {}\npub fn more() {}\n")
    repo.commit("an edit elsewhere")
    said: list[str] = []
    noted = []
    for cache in (review_cache(repo.path), None):
        with SnapshotBuilder(repo.path, cache, log=said.append) as builder:
            asked = builder.at("HEAD").asked
        noted.append((asked.rust_locks, asked.rust_folders))
    assert any("refreshed from" in line for line in said), said
    assert noted[0] == noted[1] and noted[0][0]


def test_no_graph_of_another_lock_is_taken(shop) -> None:
    """Neither that of the commit itself nor, for the next commit, the nearest that is kept."""
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"')}, {"src/other.rs": "pub fn other() {}\n"})
    for locked in ("0.3.2", "0.1.4", "0.3.2"):
        repo.write("Cargo.lock", _lock(locked))
        assert _of_commit(repo, "HEAD~1") == KNOWN[locked]
    repo.write("Cargo.lock", _lock("0.1.4").replace("version = 4\n", "version = 3\n"))
    said: list[str] = []
    assert _of_commit(repo, "HEAD", said) == OURS
    assert any("no kept graph to start from" in line for line in said), said


def _all_said(repo, ref: str, *, from_nothing: bool = False) -> list[str]:
    """All that the graph of a side says. *from_nothing*: with no other graph there to start from."""
    with SnapshotBuilder(repo.path, None if from_nothing else review_cache(repo.path)) as builder:
        graph = builder.at(ref).graph
    links = (repr((e.type, e.source_id, e.target_id, e.confidence, e.metadata)) for e in graph.iter_edges())
    return sorted([*(repr((n.id, n.metadata)) for n in graph.iter_nodes()), *links])


def _lock_of_both(version: str) -> str:
    return _lock(version).replace('["wire"]', '["uses", "wire"]') + USES


#: What becomes another one without an edit in the code: a file of the user's folder, a crate in cargo's, or a file of the commit. And how sure the call is then.
WITHOUT_AN_EDIT: dict[str, tuple[str, str | None, float | None]] = {
    "the lock has another version": ("Cargo.lock", _lock_of_both("0.1.4"), OURS),
    "the lock is gone": ("Cargo.lock", None, NOT_KNOWN),
    "a crate that no code names is gone": ("uses-3.0.0", None, NOT_KNOWN),
    "a patch comes": (".cargo/config.toml", '[patch.crates-io]\nwire = { git = "https://example.org/wire" }\n', NOT_KNOWN),
    "a folder with crates comes": (".cargo/config.toml", 'paths = ["../wire"]\n', NOT_KNOWN),
}


@pytest.mark.parametrize("ref", ["HEAD", "WORKTREE"])
@pytest.mark.parametrize("other", [False, True], ids=["the same commit", "another commit"])
@pytest.mark.parametrize("is_marked", [False, True], ids=["as unpacked", "marked by cargo"])
@pytest.mark.parametrize(("what", "text", "sure"), WITHOUT_AN_EDIT.values(), ids=WITHOUT_AN_EDIT)
def test_an_update_sees_what_the_lock_was_judged_by(
    shop, tmp_path: Path, what: str, text: str | None, sure: float | None, is_marked: bool, other: bool, ref: str
) -> None:
    """Between the graph that judged the lock and the one that is asked for lies one of an unrelated edit, which did not judge it again."""
    for crate in (tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f").iterdir() if is_marked else ():
        (crate / ".cargo-ok").write_text('{"v":1}')
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"\nuses = "3"'), "src/other.rs": "pub fn other() {}\n"})
    repo.write("Cargo.lock", _lock_of_both("0.3.2"))
    assert _of_commit(repo) == ITS_OWN
    repo.write("src/other.rs", "pub fn other() {}\npub fn more() {}\n")
    repo.commit("an edit elsewhere")
    said: list[str] = []
    assert _of_commit(repo, "HEAD", said) == ITS_OWN
    assert any("refreshed from" in line for line in said), said
    assert any("the links of the others taken over" in line for line in said), said  # nothing has changed that the lock was judged by
    place = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f" / what if what.startswith("uses") else repo.path / what
    if text is not None:
        repo.write(what, text)
    elif place.is_dir():
        place.rename(tmp_path / "aside")
    else:
        place.unlink()
    if other:
        repo.write("note.txt", "mine\n")
    if other or what.startswith(".cargo"):
        repo.commit("no code")
    assert _of_commit(repo, ref) == sure
    assert _all_said(repo, ref) == _all_said(repo, ref, from_nothing=True)


@pytest.mark.parametrize("ref", ["HEAD", "WORKTREE"])
@pytest.mark.parametrize("other", [False, True], ids=["the same commit", "another commit"])
@pytest.mark.parametrize("is_edited", [False, True], ids=["at once", "after an edit elsewhere"])
def test_a_lock_counts_as_soon_as_its_last_crate_is_here(shop, tmp_path: Path, is_edited: bool, other: bool, ref: str) -> None:
    """Each build needs `uses`, which no code names, and cargo fetches it only after a review that had to do without it."""
    place, aside = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/uses-3.0.0", tmp_path / "aside"
    place.rename(aside)
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"\nuses = "3"'), "src/other.rs": "pub fn other() {}\n"})
    repo.write("Cargo.lock", _lock_of_both("0.3.2"))
    assert _of_commit(repo) == NOT_KNOWN
    if is_edited:
        repo.write("src/other.rs", "pub fn other() {}\npub fn more() {}\n")
        repo.commit("an edit elsewhere")
        assert _of_commit(repo) == NOT_KNOWN
    aside.rename(place)
    if other:
        repo.write("note.txt", "mine\n")
        repo.commit("no code")
    assert _of_commit(repo, ref) == ITS_OWN
    assert _all_said(repo, ref) == _all_said(repo, ref, from_nothing=True)


@pytest.mark.parametrize("is_built", [False, True], ids=["of a review", "of a build"])
def test_open_edits_take_no_graph_from_before_the_lock(shop, is_built: bool) -> None:
    """No Rust is edited, so what the call says comes from the graph that the open files start from."""
    repo = shop({"Cargo.toml": _cargo('"0.3"')})
    if is_built:
        assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path)]).exit_code == 0
    else:
        assert _of_commit(repo) == NOT_KNOWN
    repo.write("Cargo.lock", _lock("0.3.2"))
    repo.write("note.txt", "mine\n")
    assert _of_commit(repo, "WORKTREE") == ITS_OWN


@pytest.mark.parametrize(("locked", "sure"), [("0.1.4", OURS), (None, NOT_KNOWN)], ids=["another one", "the first one"])
@pytest.mark.parametrize("is_open", [False, True], ids=["of two commits", "of open edits"])
def test_a_lock_that_cargo_writes_during_a_review_is_none_of_its(
    shop, monkeypatch: pytest.MonkeyPatch, is_open: bool, locked: str | None, sure: float
) -> None:
    """The head starts from the graph of the base, so it has the same lock, and is kept under its name. The file with the call is read anew."""
    repo = shop({"Cargo.toml": _cargo('">=0.1, <0.4"')}, {"src/other.rs": "pub fn other() {}\n"})
    repo.write("src/pay.rs", FILES["src/pay.rs"] + "pub fn more() {}\n")
    if not is_open:
        repo.commit("two")
    if locked is not None:
        repo.write("Cargo.lock", _lock(locked))
    derive = snapshot._derive

    def then_cargo_builds(*given):
        made = derive(*given)
        repo.write("Cargo.lock", _lock("0.3.2"))
        return made

    with monkeypatch.context() as meanwhile, SnapshotBuilder(repo.path, review_cache(repo.path)) as builder:
        meanwhile.setattr(snapshot, "_derive", then_cargo_builds)
        before, after, _seconds = builder.pair("HEAD~1", "WORKTREE" if is_open else "HEAD")
    assert [_link(side.graph) for side in (before, after)] == [sure, sure]
    assert _of_commit(repo) == ITS_OWN


def test_no_answer_of_another_lock_is_taken(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_answer, "_codex", lambda: ("codex",))
    repo = shop({"Cargo.toml": _cargo('"0.1"')}, {"src/other.rs": "pub fn other() {}\n"})
    base, head = (resolve_ref(repo.path, ref) for ref in ("HEAD~1", "HEAD"))
    keys = [kept_answer.key(repo.path, Report(base, head, base, head), "model", "")]
    for locked in KNOWN:
        repo.write("Cargo.lock", _lock(locked))
        keys.append(kept_answer.key(repo.path, Report(base, head, base, head), "model", ""))
    assert None not in keys and len(set(keys)) == 3


def test_no_answer_from_before_another_repository_lay_there_is_taken(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_answer, "_codex", lambda: ("codex",))
    repo = shop({"Cargo.toml": _cargo('"0.3"')})
    repo.write("Cargo.lock", _lock("0.3.2"))
    keys = [kept_answer.key(repo.path, Report("HEAD", "WORKTREE", repo.head(), "WORKTREE"), "model", "")]
    GitRepo(repo.path / "crates/sub").commit("one")
    keys.append(kept_answer.key(repo.path, Report("HEAD", "WORKTREE", repo.head(), "WORKTREE"), "model", ""))
    assert None not in keys and len(set(keys)) == 2


def _errors(repo) -> set[str]:
    found = review(repo.path, "HEAD~1..HEAD").findings
    return {f"{at.path}:{at.line}" for f in found if f.rule == "removed-still-referenced" for at in f.places}


@pytest.mark.parametrize(
    ("asked", "locked", "errors"), [("0.3", "0.3.2", set()), ("0.1", "0.3.2", {"src/pay.rs:4"}), ("0.1", "0.1.4", {"src/pay.rs:4"})]
)
def test_a_true_error_stays(shop, asked: str, locked: str, errors: set[str]) -> None:
    """Without our `status` the call is broken under wire 0.1, and never was ours under 0.3."""
    repo = shop({"Cargo.toml": _cargo(f'"{asked}"')}, {"src/core.rs": TRAIT})
    repo.write("Cargo.lock", _lock(locked))
    assert _errors(repo) == errors


def test_a_lock_of_the_commit_wins_and_nothing_else_is_taken(shop) -> None:
    repo = shop(
        {"Cargo.toml": _cargo('">=0.1, <0.4"'), "tools/Cargo.toml": _cargo('"0.3"').replace("shop", "tools"), ".gitignore": "secret\n"}
    )
    repo.write("tools/Cargo.lock", _lock("0.3.2").replace("shop", "tools"))  # of another package, which is no part of this one
    repo.write("secret", "mine\n")
    assert _of_commit(repo) == NOT_KNOWN
    repo.write("Cargo.lock", _lock("0.1.4"))
    repo.commit("a lock")
    repo.write("Cargo.lock", _lock("0.3.2"))
    before = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=repo.path, capture_output=True, text=True, check=True).stdout
    with SnapshotBuilder(repo.path) as builder:
        side = builder.at("HEAD")
        assert _link(side.graph) == OURS and "Cargo.lock" in side.files and "tools/Cargo.lock" in side.files
        assert not (side.root / "secret").exists()
    after = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=repo.path, capture_output=True, text=True, check=True).stdout
    assert before == after


def test_open_edits_are_reviewed_with_the_same_lock(shop) -> None:
    repo = shop({"Cargo.toml": _cargo('"0.3"')})
    repo.write("Cargo.lock", _lock("0.3.2"))
    repo.write("src/core.rs", TRAIT)
    found = review(repo.path, base="HEAD").findings
    assert not [f for f in found if f.rule == "removed-still-referenced"]


#: From the tables of The Cargo Book, "Specifying Dependencies": a requirement, versions that meet it, and versions that do not.
REQUIREMENTS = [
    ("1.2.3", "1.2.3 1.9.0 1.2.3+meta", "1.2.2 2.0.0 1.3.0-rc.1"),
    ("0.2.3", "0.2.3 0.2.9", "0.3.0 0.2.2"),
    ("0.0.3", "0.0.3", "0.0.4"),
    ("0.0", "0.0.9", "0.1.0"),
    ("0", "0.9.1", "1.0.0"),
    ("~1.2.3", "1.2.9", "1.3.0"),
    ("~1", "1.9.0", "2.0.0"),
    ("*", "7.0.0", "7.0.0-rc.1"),
    ("1.*", "1.9.0", "2.0.0"),
    ("1.2.*", "1.2.9", "1.3.0"),
    (">= 1.2, < 1.5", "1.2.0 1.4.9", "1.5.0 1.1.9"),
    ("> 1.2", "1.3.0", "1.2.9"),
    ("<= 1.2", "1.2.9", "1.3.0"),
    ("=1.2.3", "1.2.3 1.2.3+meta", "1.2.4"),
    ("=1.2", "1.2.9", "1.3.0"),
    ("1.0.0-rc.2", "1.0.0-rc.10 1.0.0 1.4.0", "1.0.0-rc.1 1.4.0-rc.1"),
    ("one", "", "1.0.0"),
]


@pytest.mark.parametrize(("asked", "meet", "do_not"), REQUIREMENTS, ids=[asked for asked, _meet, _not in REQUIREMENTS])
def test_a_requirement_means_what_cargo_means(asked: str, meet: str, do_not: str) -> None:
    assert {version: fits(asked, version) for version in f"{meet} {do_not}".split()} == {
        v: v in meet.split() for v in f"{meet} {do_not}".split()
    }


@pytest.mark.parametrize("asked", ["1.*.3", "*.1", "1.2-beta", "01.2", ">=*", "*, 1", "1.2.3-beta..2", "", "1.2.3.4"])
def test_a_requirement_that_cargo_does_not_read(asked: str) -> None:
    assert not any(fits(asked, version) for version in ("1.2.3", "1.2.3-beta.2", "7.0.0"))


@pytest.mark.parametrize(
    ("said", "is_it"),
    [
        ({"version": "1"}, True),
        ({"version": "2"}, False),
        ({"version": "1", "git": "https://example.org/wire"}, False),
        ({"version": "1", "registry": "corp"}, False),
        ({"version": "1", "registry-index": "https://example.org/index"}, False),
        ({"version": "1", "path": "../wire"}, False),
        ({}, False),
    ],
)
def test_a_package_comes_from_where_it_is_asked_for(said: dict, is_it: bool) -> None:
    assert is_asked_for(said, "1.2.0") == is_it
