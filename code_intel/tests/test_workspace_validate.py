"""Workspace.validate, one rule per test: which mount layouts and directories a workspace accepts, and which error
comes first when several apply."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.repo_config import ConfigError, RepoSpec, legacy_frontend_config
from code_intel.workspace import RepoMount, Workspace


def repo(tmp_path: Path, name: str, mount: str, *, exists: bool = True) -> RepoMount:
    root = tmp_path / name
    if exists:
        root.mkdir(exist_ok=True)
    return RepoMount(spec=RepoSpec(name=name, path=root), root=root, mount=mount)


def error(ws: Workspace, **kwargs: bool) -> str | None:
    try:
        ws.validate(**kwargs)
    except ConfigError as exc:
        return str(exc)
    return None


# ---------------------------------------------------------------------------------------------------- root mounts


def test_one_repo_at_the_root_and_others_beside_it_is_valid(tmp_path: Path) -> None:
    assert error(Workspace((repo(tmp_path, "api", ""), repo(tmp_path, "web", "web/")))) is None


def test_two_repos_at_the_root_are_refused_and_every_root_is_named(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "a", ""), repo(tmp_path, "b", "b/"), repo(tmp_path, "c", ""), repo(tmp_path, "d", "")))
    assert error(ws) == "only one repo can be mounted at the root: a, c, d"


def test_roots_are_named_in_config_order(tmp_path: Path) -> None:
    assert error(Workspace((repo(tmp_path, "b", ""), repo(tmp_path, "a", "")))) == "only one repo can be mounted at the root: b, a"


def test_one_object_listed_twice_at_the_root_counts_twice(tmp_path: Path) -> None:
    root = repo(tmp_path, "a", "")  # current behaviour; from_config never lists one object twice
    assert error(Workspace((root, root))) == "only one repo can be mounted at the root: a, a"


# ---------------------------------------------------------------------------------------------------- nested mounts


def test_a_mount_inside_another_is_refused(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "admin", "web/admin/"), repo(tmp_path, "web", "web/")))
    assert error(ws) == "mount 'web/admin/' (admin) is inside mount 'web/' (web)"


def test_two_repos_at_one_mount_are_refused(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "one", "x/"), repo(tmp_path, "two", "x/")))
    assert error(ws) == "mount 'x/' (two) is inside mount 'x/' (one)"


def test_a_repository_listed_twice_is_refused(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "one", "x/"), repo(tmp_path, "one", "x/")))
    assert error(ws) == "mount 'x/' (one) is inside mount 'x/' (one)"


def test_a_shared_name_prefix_is_not_nesting(tmp_path: Path) -> None:
    assert error(Workspace((repo(tmp_path, "a", "app/"), repo(tmp_path, "b", "apps/"), repo(tmp_path, "c", "app2/")))) is None


def test_the_first_nested_pair_in_config_order_is_named(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "p", "p/"), repo(tmp_path, "q", "q/"), repo(tmp_path, "qi", "q/i/"), repo(tmp_path, "pi", "p/i/")))
    assert error(ws) == "mount 'p/i/' (pi) is inside mount 'p/' (p)"


def test_the_root_mount_contains_every_path_but_is_not_nesting(tmp_path: Path) -> None:
    assert error(Workspace((repo(tmp_path, "root", ""), repo(tmp_path, "deep", "a/b/c/")))) is None


def test_a_mount_that_ends_with_another_is_not_nesting(tmp_path: Path) -> None:
    assert error(Workspace((repo(tmp_path, "svc", "services/web/"), repo(tmp_path, "web", "web/")))) is None


def test_the_outer_mount_is_found_in_config_order_even_after_its_inner_one(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "qi", "q/i/"), repo(tmp_path, "p", "p/"), repo(tmp_path, "pi", "p/i/"), repo(tmp_path, "q", "q/")))
    assert error(ws) == "mount 'p/i/' (pi) is inside mount 'p/' (p)"


def test_one_object_listed_twice_at_a_mount_is_not_nesting(tmp_path: Path) -> None:
    twice = repo(tmp_path, "one", "x/")  # current behaviour (an identity test); from_config never lists one object twice
    assert error(Workspace((twice, twice))) is None


# ---------------------------------------------------------------------------------------------------- directories


def test_a_missing_directory_is_refused_first_in_config_order(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "here", "h/"), repo(tmp_path, "gone", "g/", exists=False), repo(tmp_path, "lost", "l/", exists=False)))
    assert error(ws) == f"repo 'gone': directory not found: {tmp_path / 'gone'}"


def test_a_file_is_not_a_repository_directory(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("")
    assert error(Workspace((repo(tmp_path, "f", "", exists=False),))) == f"repo 'f': directory not found: {tmp_path / 'f'}"


def test_directories_are_checked_in_config_order_not_the_root_repo_first(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "m", "m/", exists=False), repo(tmp_path, "r", "", exists=False)))
    assert error(ws) == f"repo 'm': directory not found: {tmp_path / 'm'}"


def test_a_missing_directory_is_refused_when_not_strict(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "be", ""), repo(tmp_path, "fe", "frontend/", exists=False)))
    assert error(ws, strict_root=False) == f"repo 'fe': directory not found: {tmp_path / 'fe'}"


def test_a_legacy_layout_with_a_missing_frontend_is_refused(tmp_path: Path) -> None:
    (tmp_path / "be").mkdir()
    with pytest.raises(ConfigError, match="directory not found"):
        Workspace.from_config(legacy_frontend_config(tmp_path / "be", tmp_path / "fe"))


def test_the_mount_root_is_checked_not_the_configured_path(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "configured" / "web").mkdir(parents=True)  # would clash if the configured path were read
    root = RepoMount(spec=RepoSpec(name="site", path=tmp_path / "configured"), root=tmp_path / "real", mount="")
    gone = RepoMount(spec=RepoSpec(name="gone", path=tmp_path / "configured"), root=tmp_path / "missing", mount="g/")
    assert error(Workspace((root, repo(tmp_path, "web", "web/")))) is None
    assert error(Workspace((root, gone))) == f"repo 'gone': directory not found: {tmp_path / 'missing'}"


# ---------------------------------------------------------------------------------------------------- clashes with the root repo


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_a_mount_whose_first_folder_exists_in_the_root_repo_clashes(tmp_path: Path, kind: str) -> None:
    root = repo(tmp_path, "site", "")
    if kind == "folder":
        (root.root / "docs").mkdir()
    else:
        (root.root / "docs").write_text("")
    ws = Workspace((root, repo(tmp_path, "guide", "docs/manual/")))
    assert error(ws) == "mount 'docs/manual/' (guide) clashes with 'docs' in the root repo 'site'; set a different mount"


def test_only_the_first_folder_of_a_mount_can_clash(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "manual").mkdir()
    assert error(Workspace((root, repo(tmp_path, "guide", "docs/manual/")))) is None


def test_a_clash_is_allowed_when_not_strict(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "frontend").mkdir()
    ws = Workspace((root, repo(tmp_path, "fe", "frontend/")))
    assert error(ws, strict_root=False) is None
    assert error(ws) is not None


def test_without_a_root_repo_nothing_can_clash(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert error(Workspace((repo(tmp_path, "a", "a/"), repo(tmp_path, "b", "b/")))) is None


def test_the_first_clashing_mount_in_config_order_is_named(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "a").mkdir()
    (root.root / "b").mkdir()
    ws = Workspace((root, repo(tmp_path, "bee", "b/"), repo(tmp_path, "ay", "a/")))
    assert error(ws) == "mount 'b/' (bee) clashes with 'b' in the root repo 'site'; set a different mount"


def test_a_dangling_symlink_in_the_root_repo_does_not_clash(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "docs").symlink_to(tmp_path / "nowhere")
    assert error(Workspace((root, repo(tmp_path, "guide", "docs/")))) is None


# ---------------------------------------------------------------------------------------------------- what runs, in which order


def test_without_check_dirs_neither_directories_nor_clashes_are_checked(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "web").mkdir()
    ws = Workspace((root, repo(tmp_path, "web", "web/"), repo(tmp_path, "gone", "g/", exists=False)))
    assert error(ws, check_dirs=False) is None


@pytest.mark.parametrize(
    ("mounts", "message"),
    [
        (("", ""), "only one repo can be mounted at the root: a, b"),
        (("x/", "x/y/"), "mount 'x/y/' (b) is inside mount 'x/' (a)"),
    ],
)
def test_mount_errors_are_found_even_without_check_dirs(tmp_path: Path, mounts: tuple[str, str], message: str) -> None:
    ws = Workspace((repo(tmp_path, "a", mounts[0], exists=False), repo(tmp_path, "b", mounts[1], exists=False)))
    assert error(ws, check_dirs=False) == message


def test_two_roots_are_reported_before_nesting(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "a", ""), repo(tmp_path, "b", ""), repo(tmp_path, "c", "x/"), repo(tmp_path, "d", "x/y/")))
    message = error(ws)
    assert message is not None and message.startswith("only one repo")


def test_nesting_is_reported_before_a_missing_directory(tmp_path: Path) -> None:
    ws = Workspace((repo(tmp_path, "gone", "g/", exists=False), repo(tmp_path, "c", "x/"), repo(tmp_path, "d", "x/y/")))
    message = error(ws)
    assert message is not None and "inside mount" in message


def test_a_missing_directory_is_reported_before_a_clash(tmp_path: Path) -> None:
    root = repo(tmp_path, "site", "")
    (root.root / "web").mkdir()
    ws = Workspace((root, repo(tmp_path, "web", "web/"), repo(tmp_path, "gone", "g/", exists=False)))
    message = error(ws)
    assert message is not None and "directory not found" in message
