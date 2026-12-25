"""A review reads each file of a commit, also those that the project keeps from its releases (``export-ignore``)."""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from code_intel.review.engine import review
from code_intel.review.snapshot import extract

FILES = {
    "shop/tax.py": "def rate(place):\n    return 1\n",
    "scripts/bill.py": "from shop.tax import rate\n\n\ndef bill():\n    return rate(1)\n\n\nbill()\n",
    "tests/test_tax.py": "from shop.tax import rate\n\n\ndef test_rate():\n    assert rate(1) == 1\n",
}


def _said(git_repo, name: str, attributes: str) -> list[tuple[str, str, list[str]]]:
    repo = git_repo(name)
    for path, text in (FILES | {".gitattributes": attributes}).items():
        repo.write(path, text)
    repo.commit("shop")
    repo.write("shop/tax.py", "def rate(place, year):\n    return 1\n")
    repo.commit("the rate of a year")
    return _rows(review(repo.path, "HEAD~1..HEAD").findings)


def _rows(found) -> list[tuple[str, str, list[str]]]:
    return sorted((each.rule, each.message, sorted(f"{at.path}:{at.line}" for at in each.evidence)) for each in found)


def test_a_caller_in_a_folder_that_the_releases_leave_out_is_named(git_repo):
    kept_out = _said(git_repo, "kept-out", "scripts/ export-ignore\ntests/ export-ignore\n")
    assert "scripts/bill.py:5" in str(kept_out) and "tests/test_tax.py:5" in str(kept_out)
    assert kept_out == _said(git_repo, "plain", "")


@pytest.mark.parametrize("folder", ["scripts", "shop"], ids=["kept from the releases", "in them"])
def test_files_whose_name_the_disk_refuses_are_left_out_alone_and_named(git_repo, tmp_path, folder):
    """A Mac holds no name that is no UTF-8, and git's own checkout leaves such a file out. Linux holds it. The change edits both."""
    said = _said(git_repo, "shop", "scripts/ export-ignore\n")
    repo, commits, name = tmp_path / "shop", list[str](), f"{folder}/caf\udce9/%s.toml"

    def git(*command: str, given: bytes = b"") -> str:
        return subprocess.run(["git", *command], cwd=repo, input=given, capture_output=True, check=True).stdout.decode().strip()

    for side in ("HEAD~1", "HEAD"):
        git("read-tree", side)
        blob = git("hash-object", "-w", "--stdin", given=f"side = '{side}'\n".encode())
        git(
            "update-index",
            "--add",
            "-z",
            "--index-info",
            given="".join(f"100644 {blob}\t{name % n}\0" for n in (1, 2)).encode(errors="surrogateescape"),
        )
        commits.append(git("commit-tree", git("write-tree"), "-m", side, *(("-p", commits[-1]) if commits else ())))
    try:
        (tmp_path / name.split("/")[1]).mkdir()
        holds_it = True
    except OSError:
        holds_it = False
    report = review(repo, f"{commits[0]}..{commits[1]}")
    assert _rows(report.findings) == said
    assert {file["path"] for file in report.files} == {"shop/tax.py", *(f"{folder}/caf\\xe9/{n}.toml" for n in (1, 2))}
    assert [all(f"{folder}/caf\\xe9/{n}.toml" in note for n in (1, 2)) for note in report.notes if "this disk" in note] == (
        [] if holds_it else [True]
    )


def test_such_a_file_is_written_as_the_others_are_and_the_repository_stays_as_it_is(git_repo, tmp_path):
    """With the attributes and the settings of the user's own, one of them in a file that the settings name by its place, from a working
    tree beside the first; two at one time; and git's folder can only be read."""
    repo = git_repo("shop")
    files = {"a.py": "1\n", "tests/deep/t.py": "2\n", "docs/run.sh": "3\n", "docs/plain.txt": "4\n"}
    marks = "tests/ export-ignore\n[attr]kept export-ignore\ndocs kept\n*.sh text eol=crlf\n*.txt text\n.gitattributes export-ignore\n"
    for name, text in (files | {".gitattributes": marks}).items():
        repo.write(name, text)
    sha, side = repo.commit("one"), tmp_path / "side"
    repo.git("worktree", "add", "-q", str(side), "HEAD~0")
    # one for this place alone, and one that is on for it has no value
    (repo.path / ".git/mine.cfg").write_text('[filter "plus"]\n\tsmudge = sed s/^/9/\n[core]\n\tautocrlf\n')
    repo.git("config", "includeIf.gitdir:**/shop/.git/**.path", "mine.cfg")
    (repo.path / ".git/info/attributes").write_text("t.py filter=plus")
    held = {p: p.read_bytes() for p in (repo.path / ".git").rglob("*") if p.is_file()}
    folders = [repo.path / ".git", *(p for p in (repo.path / ".git").rglob("*") if p.is_dir())]
    for folder in folders:
        folder.chmod(0o555)
    out = tmp_path / "out"
    out.mkdir()
    try:
        with ThreadPoolExecutor() as at_once:
            list(at_once.map(lambda n: extract(side, sha, out / n), ("one", "two")))
    finally:
        for folder in folders:
            folder.chmod(0o755)
    texts = {"a.py": "1", "tests/deep/t.py": "92", "docs/run.sh": "3", "docs/plain.txt": "4", ".gitattributes": marks.strip()}
    written = {name: text.replace("\n", "\r\n").encode() + b"\r\n" for name, text in texts.items()}
    for into in (out / "one", out / "two"):
        assert {p.relative_to(into).as_posix(): p.read_bytes() for p in into.rglob("*") if p.is_file()} == written
    assert sorted(p.name for p in out.iterdir()) == ["one", "two"]  # nothing is left beside them
    assert {p: p.read_bytes() for p in (repo.path / ".git").rglob("*") if p.is_file()} == held


@pytest.mark.parametrize("mark", ["", "tests/ export-ignore\n"], ids=["no mark", "a mark"])
def test_a_clone_that_lacks_files_fetches_them_together_and_is_not_tidied_up(git_repo, tmp_path, monkeypatch, mark):
    """The way to its server is a setting for the place of the clone, as a key for each folder of work is. What git tidies up of its own
    accord there, it would do through links into the user's repository."""
    repo = git_repo("shop")
    repo.write(".gitattributes", mark + "*.md text\n")
    for n in range(5):
        repo.write(f"tests/t{n}.py", f"{n}\n")
        repo.write(f"part{n}/.gitattributes", f"*.t{n} text\n")
    sha = repo.commit("one")
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    server = tmp_path / "server"
    server.write_text('#!/bin/sh\nfor asked; do :; done\nexec sh -c "$asked"\n')
    server.chmod(0o755)
    lacks, way = tmp_path / "lacks", f"core.sshCommand={server}"
    repo.git("-c", way, "clone", "-q", "--no-checkout", "--filter=blob:none", f"ssh://nowhere{repo.path}", str(lacks))
    (lacks / ".git/here.cfg").write_text(f"[core]\n\tsshCommand = {server}\n")
    for setting in (("gc.auto", "1"), ("includeIf.gitdir:**/lacks/.git.path", "here.cfg")):
        subprocess.run(["git", "config", *setting], cwd=lacks, check=True)
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))
    extract(lacks, sha, tmp_path / "out")
    assert len(list((tmp_path / "out/tests").iterdir())) == 5
    started = [line.partition("built-in: git ")[2] for line in (tmp_path / "trace").read_text().splitlines() if "built-in: git " in line]
    # at most the attributes, the files, and those that are left out: how many of these go together is git's own matter
    assert 1 <= sum(line.startswith("fetch ") for line in started) <= 3 < len(list((tmp_path / "out").rglob(".gitattributes")))
    assert not [line for line in started if line.startswith(("gc", "maintenance", "repack", "pack-refs"))]
