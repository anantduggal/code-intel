"""An import matched by its last name alone, with several modules equally near: the same pick in every build."""

from __future__ import annotations

from code_intel.tests.differential import Repo, run_replay

TIED = {
    "pkg_a/__init__.py": "",
    "pkg_a/utils.py": "def helper():\n    return 'a'\n",
    "pkg_b/__init__.py": "",
    "pkg_b/utils.py": "def helper():\n    return 'b'\n",
    "app/__init__.py": "",
    # no app/utils.py: the resolver falls back to modules named utils, pkg_a's and pkg_b's equally near
    "app/x.py": "import app.utils\n\n\ndef f():\n    return app.utils.helper()\n",
    **{f"app/filler{i}.py": f"def g{i}():\n    return {i}\n" for i in range(8)},
}


def test_a_refresh_breaks_a_suffix_tie_as_a_full_build_does(tmp_path) -> None:
    """A full build lists files in path order, but a refresh holds the files it re-adds last. When a new module
    ``pkg_0/utils.py`` ties with the old ones, the refresh must still pick it, as the full build does."""

    def seed(repo: Repo) -> None:
        for path, text in TIED.items():
            repo.write(path, text)

    def add_first(repo: Repo) -> None:
        repo.write("pkg_0/__init__.py", "")
        repo.write("pkg_0/utils.py", "def helper():\n    return '0'\n")

    def edit_a(repo: Repo) -> None:
        repo.write("pkg_a/utils.py", "def helper():\n    return 'a2'\n")

    steps = [("seed", seed), ("add_first", add_first), ("edit_a", edit_a)]
    for step in run_replay(tmp_path, steps)[1:]:
        assert step.incremental_path_taken
        assert not step.strict, step.name
        assert not step.db_diff, step.name
