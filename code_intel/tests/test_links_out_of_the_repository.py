"""A symbolic link that leads out of the repository is not read: not by a build, not by a review of the working
tree, not by an answer after either."""

from __future__ import annotations

import re
import shutil
import unicodedata

import pytest
from click.testing import CliRunner

from code_intel.advanced.resolve import NodeInfo
from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.engine import review
from code_intel.review.removed_uses import named_in_code
from code_intel.review.snapshot import WORKTREE, Snapshot, SnapshotBuilder, tracked_worktree
from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.conftest import GitRepo
from pipeline.scan import leads_out, left_out, read_file, tracked_files

OUTSIDE = {
    "py": 'def outside_py(a):\n    """Text from outside."""\n    return a\n',
    "ts": "/** Text from outside. */\nexport function outside_ts(a: number) { return a }\n",
    "go": "package ext\n\n// Text from outside.\nfunc outside_go(a int) int { return a }\n",
    "rs": "/// Text from outside.\npub fn outside_rs(a: i32) -> i32 { a }\n",
}
INSIDE = "def inside(a):\n    return a\n"


@pytest.fixture
def linked(tmp_path) -> GitRepo:
    """A repository with, per language, a file link, a link to a link, and a folder a link replaced after the commit."""
    out = tmp_path / "outside"
    for name in OUTSIDE:
        (out / name).mkdir(parents=True)
        (out / name / f"in.{name}").write_text(OUTSIDE[name])
    (out / "AGENTS.md").write_text("# Notes\n\nText from outside.\n")
    repo = GitRepo(tmp_path / "repo")
    repo.write("app/real.py", "def real(a):\n    return a\n")
    repo.write("data/target.txt", INSIDE)
    (repo.path / "app/inside.py").symlink_to("../data/target.txt")
    (repo.path / "app/AGENTS.md").symlink_to(out / "AGENTS.md")
    for name, text in OUTSIDE.items():
        repo.write(f"ext_{name}/in.{name}", text.replace("outside", "replaced"))
        (repo.path / f"app/file.{name}").symlink_to(out / name / f"in.{name}")
        (repo.path / f"hop_{name}").symlink_to(out / name / f"in.{name}")
        (repo.path / f"app/chain.{name}").symlink_to(f"../hop_{name}")
    repo.commit("base")
    for name in OUTSIDE:
        shutil.rmtree(repo.path / f"ext_{name}")
        (repo.path / f"ext_{name}").symlink_to(out / name)
    return repo


def _outside(graph: KnowledgeGraph) -> list[str]:
    return sorted(n.id for n in graph.iter_nodes() if "outside_" in repr(n) or "from outside" in repr(n))


def _build(repo: GitRepo, *args: str) -> tuple[str, KnowledgeGraph]:
    db = repo.path.parent / "out/graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *args])
    assert res.exit_code == 0, res.output
    from code_intel.freshness.revisions import resolve_graph

    return res.output, KnowledgeGraph.deserialize(resolve_graph(db).parent / "graph.pickle")[0]


def test_only_a_link_out_of_the_repository_is_left_out(linked):
    names = ["app/real.py", "app/inside.py", "app/file.py", "app/chain.py", "ext_py/in.py", "app/gone.py"]
    assert leads_out(linked.path, names) == ["app/file.py", "app/chain.py", "ext_py/in.py"]
    for listed in (tracked_files(linked.path), tracked_worktree(linked.path)):
        assert {"app/real.py", "app/inside.py"} <= set(listed) and not leads_out(linked.path, listed)


def test_a_path_that_starts_outside_leads_out_without_a_link(linked):
    out = ["/etc/hosts", "../outside/py/in.py", "app/../../outside/py/in.py", "./../outside/py/in.py", "none/../../outside/py/in.py"]
    inside = ["app/real.py", "app/../app/real.py", "./app/real.py", "../repo/app/real.py"]
    assert leads_out(linked.path, out + inside) == out
    assert [read_file(linked.path, p) is None for p in out + inside] == [True] * len(out) + [False] * len(inside)


def test_a_path_a_model_made_up_is_a_file_that_is_not_there(linked):
    made_up = ["//app/real.py", "//", "///etc/hosts", "app//gone.py", "a/" * 3000 + "b.py", "app/\0.py", "../\0.py", ""]
    assert [read_file(linked.path, path) for path in made_up] == [None] * len(made_up)
    assert read_file(linked.path, "app//real.py")


def test_a_folder_that_is_no_repository_leaves_nothing_to_name(tmp_path):
    """A ``--frontend`` folder outside git builds as before: with a warning, and without its files."""
    (tmp_path / "front").mkdir()
    assert left_out([tmp_path / "front", tmp_path / "absent", None]) == ""


def test_a_root_below_the_top_of_the_repository_may_link_beside_itself(tmp_path):
    """A ``--frontend`` folder of the same repository: its links to the shared code next to it are read."""
    repo = GitRepo(tmp_path / "repo")
    repo.write("shared/a.ts", "export const a = 1\n")
    (repo.path / "web").mkdir()
    (repo.path / "web/a.ts").symlink_to("../shared/a.ts")
    (repo.path / "web/b.ts").symlink_to(tmp_path / "b.ts")
    repo.commit("base")
    assert tracked_files(repo.path / "web") == ["a.ts"]


def test_a_build_reads_no_file_outside_the_repository_and_names_what_it_left_out(linked):
    said, graph = _build(linked)
    assert _outside(graph) == []
    assert any(n.name == "inside" for n in graph.iter_nodes())
    assert "leads out of the repository" in said and "app/file.py" in said


def test_a_long_list_is_cut_and_says_what_names_the_rest(tmp_path):
    repo = GitRepo(tmp_path / "repo")
    repo.write("real.py", INSIDE)
    (tmp_path / "in.py").write_text(OUTSIDE["py"])
    repo.commit("base")
    names = [f"link{i:02}.py" for i in range(12)]
    for name in names:
        (repo.path / name).symlink_to(tmp_path / "in.py")
    report = review(repo.path)
    [note] = [n for n in report.notes if "leads out of the repository" in n]
    assert names[9] in note and names[10] not in note and "and 2 more (--format json names all)" in note
    assert report.to_dict()["stats"]["not_read"] == names
    repo.commit("links")
    said, _ = _build(repo)
    assert names[9] in said and names[10] not in said and "and 2 more (--verbose names all)" in said
    said, _ = _build(repo, "--verbose")
    assert all(name in said for name in names) and "more (" not in said


def test_an_incremental_build_drops_a_folder_that_a_link_replaced(linked):
    out = {n: (linked.path / f"ext_{n}").resolve() for n in OUTSIDE}
    for name in OUTSIDE:
        (linked.path / f"ext_{name}").unlink()
    linked.git("checkout", "-q", "--", ".")
    _, graph = _build(linked)
    assert any(n.name == "replaced_py" for n in graph.iter_nodes())
    for name in OUTSIDE:
        shutil.rmtree(linked.path / f"ext_{name}")
        (linked.path / f"ext_{name}").symlink_to(out[name])
    _, graph = _build(linked, "--incremental")
    assert _outside(graph) == [] and not any(n.name.startswith("replaced") for n in graph.iter_nodes())


@pytest.mark.parametrize("spell", [str.upper, lambda name: unicodedata.normalize("NFD", name)], ids=["case", "unicode"])
def test_another_spelling_of_the_folder_keeps_the_links_inside(tmp_path, spell):
    """A disk that takes two spellings for one folder: git answers with the one on disk, the caller typed the other."""
    repo = GitRepo(tmp_path / "caf\u00e9")
    repo.write("real/x.py", INSIDE)
    (repo.path / "near.py").symlink_to("real/x.py")
    (repo.path / "far.py").symlink_to(tmp_path / spell("caf\u00e9") / "real/x.py")
    (repo.path / "out.py").symlink_to(tmp_path / "x.py")
    repo.commit("base")
    typed = tmp_path / spell("caf\u00e9")
    if not typed.is_dir():
        pytest.skip("this disk tells the two spellings apart")
    for root in (repo.path, typed):
        assert tracked_files(root) == ["far.py", "near.py", "real/x.py"]


def test_a_text_file_that_c_code_includes_is_not_read_through_a_link(tmp_path):
    repo = GitRepo(tmp_path / "repo")
    (tmp_path / "cmds.def").write_text("CMD(named_outside)\n")
    repo.write(
        "c/real.c", '#define CMD(f) f,\nstatic int named_outside(void) { return 1; }\nint (*t[])(void) = {\n#include "cmds.def"\n};\n'
    )
    (repo.path / "c/cmds.def").symlink_to(tmp_path / "cmds.def")
    repo.commit("base")
    _, graph = _build(repo)
    [node] = [n for n in graph.iter_nodes() if n.name == "named_outside"]
    assert "cmds.def" not in repr(node)


def test_a_stub_beside_a_module_is_not_read_through_a_link(tmp_path):
    repo = GitRepo(tmp_path / "repo")
    (tmp_path / "m.pyi").write_text("outside_name: int\n")
    repo.write("p/m.py", INSIDE)
    repo.write("p/near.py", INSIDE)
    repo.write("p/use.py", "from p.m import outside_name\nfrom p.near import inside_name\n")
    repo.write("stubs/near.pyi", "inside_name: int\n")
    (repo.path / "p/m.pyi").symlink_to(tmp_path / "m.pyi")
    (repo.path / "p/near.pyi").symlink_to("../stubs/near.pyi")
    repo.commit("base")
    _, graph = _build(repo)
    [use] = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path == "p/use.py"]
    assert use.metadata is not None
    assert "outside_name" in repr(use.metadata["unbound_imports"]) and "inside_name" not in repr(use.metadata["unbound_imports"])


def test_the_api_and_flag_files_of_a_frontend_are_not_read_through_a_link(tmp_path):
    from pipeline.api_client_mapper import _extract_api_calls
    from pipeline.feature_flag_detector import _BE_SCHEMA_FILE, _FE_FLAG_FILE, _extract_be_flags, _extract_fe_flags

    repo = GitRepo(tmp_path / "repo")
    texts = {
        "packages/app/src/api/x.ts": 'export const get = () => request.get("/v1/outside")\n',
        _FE_FLAG_FILE: "export const FeatureFlagSchemas = { outside_flag: z.boolean() }\n",
        _BE_SCHEMA_FILE: 'class FlagExperiment(str, Enum):\n    OUTSIDE = "outside_flag"\n',
    }
    read = (_extract_api_calls, _extract_fe_flags, _extract_be_flags)
    for path, text in texts.items():
        repo.write(path, text)
    repo.commit("base")
    assert all(extract(repo.path) for extract in read)  # each reads its file when it is one
    for i, path in enumerate(texts):
        (repo.path / path).rename(tmp_path / f"out{i}")
        (repo.path / path).symlink_to(tmp_path / f"out{i}")
    assert not any(extract(repo.path) for extract in read)


def test_a_frontend_beside_the_repository_is_held_to_its_own_root(tmp_path):
    repo = GitRepo(tmp_path / "repo")
    repo.write("app/real.py", INSIDE)
    repo.commit("base")
    (tmp_path / "in.ts").write_text(OUTSIDE["ts"])
    front = GitRepo(tmp_path / "front")
    front.write("src/real.ts", "export function real() { return 1 }\n")
    (front.path / "src/file.ts").symlink_to(tmp_path / "in.ts")
    front.commit("base")
    said, graph = _build(repo, "--frontend", str(front.path))
    assert _outside(graph) == [] and "front/src/file.ts" in said  # two roots: which one is said


def test_a_review_of_the_working_tree_reads_no_file_outside_the_repository(linked):
    (linked.path / "app/new.py").symlink_to(linked.path.parent / "outside/py/in.py")  # not committed yet
    linked.write("app/real.py", "def real(a, b):\n    return a\n")
    with SnapshotBuilder(linked.path) as builder:
        head = builder.at(WORKTREE)
    assert _outside(head.graph) == [] and any(n.name == "inside" for n in head.graph.iter_nodes())
    assert head.lines("app/file.py") == [] and head.lines("app/inside.py") == INSIDE.splitlines()
    report = review(linked.path)
    shown = repr(report.to_dict())
    assert not [name for name in OUTSIDE if f"outside_{name}" in shown] and "Text from outside" not in shown
    [note] = [n for n in report.notes if "leads out of the repository" in n]
    assert "app/new.py" in note and "ext_py/in.py" in note and "app/file.py" not in note  # what the change touches


def test_a_changed_file_that_became_a_link_shows_nothing_of_its_target(linked):
    from code_intel.review.engine import _blob
    from code_intel.review.linemap import git_diff

    (linked.path / "app/real.py").unlink()
    (linked.path / "app/real.py").symlink_to(linked.path.parent / "outside/py/in.py")
    (linked.path / "app/new.py").symlink_to(linked.path.parent / "outside/py/in.py")
    assert _blob(linked.path, WORKTREE, "app/real.py", tracked_worktree(linked.path)) is None
    diff = git_diff(linked.path, linked.git("rev-parse", "HEAD"), WORKTREE)
    assert "outside_py" not in repr(diff.files) and "app/new.py" in diff.changed_paths()


class AllFiles:
    """A graph that holds each of the files."""

    def query(self, cypher, params=None):
        return [["app/lib.py"], ["app/real.py"], ["app/use.py"], ["ext_py/in.py"]]


def test_diff_impact_reads_nothing_of_a_file_that_became_a_link(linked):
    linked.write("app/use.py", "from app.real import real\n\nreal(1)\n")
    linked.write("app/lib.py", "def kept(a):\n    return a\n")
    linked.commit("use")
    (linked.path.parent / "outside/py/use.py").write_text("from app.lib import kept\n\nkept(1)\n")
    for name, target in (("app/real.py", "in.py"), ("app/use.py", "use.py")):
        (linked.path / name).unlink()
        (linked.path / name).symlink_to(linked.path.parent / "outside/py" / target)
    linked.write("app/lib.py", "OTHER = 1\n")
    diff = range_diff(linked.path, None)
    found = touched_symbols(linked.path, diff)
    assert not [s for s in found.symbols if "outside" in s.node.name] and {n.name for n in found.removed} >= {"real", "kept"}
    assert named_in_code(AllFiles(), linked.path, WORKTREE, {"kept", "outside_py"}) == set()


def test_the_checker_is_shown_nothing_of_a_file_that_became_a_link(linked):
    from code_intel.review.crosscheck import _excerpt

    files = frozenset(tracked_worktree(linked.path))
    assert "inside" in _excerpt(linked.path, WORKTREE, "app/inside.py", 1, files)
    assert _excerpt(linked.path, WORKTREE, "ext_py/in.py", 1, files) == ""


def test_the_docs_search_of_the_working_tree_quotes_nothing_from_outside(linked):
    from code_intel.review.docs import _repo_passages

    linked.write("docs/real.md", "# Notes\n\nWhat real does.\n")
    linked.write("ext_docs/in.md", "# Notes\n\nWhat real did.\n")
    linked.commit("docs")
    (linked.path / "ext_docs").rename(linked.path.parent / "ext_docs")
    (linked.path / "ext_docs").symlink_to(linked.path.parent / "ext_docs")
    found = [fact.path for _, fact in _repo_passages(linked.path, "", ["real"], re.compile(r"\breal\b"))]
    assert found == ["docs/real.md"]


def test_a_commit_side_is_read_as_before(linked):
    with SnapshotBuilder(linked.path) as builder:
        side: Snapshot = builder.at("HEAD")
        assert side.lines("ext_py/in.py")[0] == "def replaced_py(a):" and _outside(side.graph) == []


@pytest.fixture
def replaced(tmp_path) -> GitRepo:
    """A repository whose files a link to another one replaced after the graph was built."""
    other, repo = GitRepo(tmp_path / "other"), GitRepo(tmp_path / "repo")
    code = '# {0} because of a limit\ndef find_{0}(tracer):\n    with tracer.start_as_current_span("{0}"):\n        return 1\n'
    for r, word in ((other, "outside"), (repo, "within")):
        r.write("app/a.py", code.format(word))
        r.write("docs/notes.md", f"find_replaced_function is {word}.\n")
        r.commit(f"{word} commit")
    for name in ("app", "docs"):
        shutil.rmtree(repo.path / name)
        (repo.path / name).symlink_to(other.path / name)
    repo.write("real/b.py", code.format("within"))
    (repo.path / "near.py").symlink_to("real/b.py")
    return repo


def test_an_answer_reads_no_file_that_a_link_replaced_after_the_build(replaced):
    from code_intel.advanced.spans import SpanIndex, _source_lines
    from code_intel.advanced.tests_for import Source
    from code_intel.intent.comment_extractor import _extract_file_comments
    from code_intel.mcp.tools.impact_answer import _code_lines
    from search.text_repr import resolve_source_path

    roots = {"": replaced.path}
    spans = SpanIndex(["app/a.py", "near.py"], roots)
    spans.refresh()
    assert "outside" not in repr(spans._state) and "within" in repr(spans._state)
    for path, read in (("app/a.py", False), ("near.py", True)):
        assert (resolve_source_path(path, roots) is not None) is read
        assert bool(_source_lines({path}, roots)[path]) is read
        assert bool(Source(roots).lines(path)) is read
        assert bool(_code_lines(roots, path, 1, {})) is read
        assert bool(_extract_file_comments(path, replaced.path)) is read


def test_a_file_that_came_back_is_read_again(replaced):
    """Its size and time are those of the file the link led to."""
    from code_intel.advanced.spans import SpanIndex

    spans = SpanIndex(["app/a.py"], {"": replaced.path})
    spans.refresh()
    (replaced.path / "app").unlink()
    (replaced.path.parent / "other/app").rename(replaced.path / "app")
    spans.refresh()
    assert [s.file_path for s in spans.sites()] == ["app/a.py"]


def test_a_folder_that_became_a_link_does_not_cost_a_git_call_per_file(replaced, monkeypatch):
    from pipeline import scan

    ran, real = [], scan.subprocess.run
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **k: ran.append(a) or real(*a, **k))
    assert not any(read_file(replaced.path, f"app/{n}.py") for n in range(20)) and len(ran) <= 1


def test_a_docs_page_quotes_no_file_that_a_link_replaced(replaced):
    from code_intel.synthesis.module_docs import _Sources

    other = replaced.path.parent / "other"
    (other / "app/a.py").write_text('"""Doc from outside."""\n')
    (replaced.path / "real/b.py").write_text('"""Doc from within."""\n')
    front = GitRepo(replaced.path.parent / "front")
    (front.path / "a.py").symlink_to(other / "app/a.py")
    sources = _Sources(replaced.path, front.path)
    assert [sources.module_doc(p) for p in ("app/a.py", "near.py", "frontend/a.py")] == ["", "Doc from within.", ""]
    assert [bool(sources.text(p)) for p in ("app/a.py", "near.py", "frontend/a.py")] == [False, True, False]


def test_why_tells_nothing_of_another_repository(replaced):
    from code_intel.advanced.why import _locate, _Repo, doc_mentions

    def node(path, name):
        return NodeInfo(id=f"{path}:{name}:Function", name=name, kind="Function", file_path=path, start_line=2, end_line=4, is_test=False)

    assert _locate(node("app/a.py", "find_outside"), {"": replaced.path}, None) is None
    replaced.write("README.md", "find_replaced_function is within.\n")
    replaced.git("add", "README.md")
    found = doc_mentions(_Repo(replaced.path), node("near.py", "find_replaced_function"))
    assert [d.path for d in found] == ["README.md"]


def test_a_search_of_a_folder_without_git_follows_no_link_out(tmp_path):
    from code_intel.skills.source import source_files

    (tmp_path / "folder").mkdir()
    (tmp_path / "folder/a.py").write_text(INSIDE)
    (tmp_path / "b.py").write_text(INSIDE)
    (tmp_path / "folder/b.py").symlink_to(tmp_path / "b.py")
    assert source_files(tmp_path / "folder") == ["a.py"]


HIDDEN = "def key():\n    x = 1\n    return 'hidden-value'\n"


@pytest.fixture
def ignoring(tmp_path) -> GitRepo:
    """A repository with code in files that git ignores."""
    repo = GitRepo(tmp_path / "repo")
    repo.write(".gitignore", "private/\n*.local.py\n.env\n")
    repo.write("a.py", "from kept.b import key\n\n\ndef one():\n    return key()\n")
    repo.write("kept/b.py", "def key():\n    return 'ours'\n")
    repo.commit("base")
    repo.write("private/b.py", HIDDEN)
    repo.write("own.local.py", HIDDEN)
    repo.write(".env", "A = 1\ndef (:\nTOKEN = 'hidden-value'\n")  # as code it does not parse: such a file is shown whole
    return repo


def _link(repo: GitRepo, name: str, target: str) -> None:
    path = repo.path / name
    if path.is_dir():
        shutil.rmtree(path)
    path.unlink(missing_ok=True)
    path.symlink_to(target)


WAYS = {"folder": ("kept", "private"), "file": ("kept/b.py", "../own.local.py"), "new": ("n.py", "own.local.py"), "whole": ("n.py", ".env")}


@pytest.mark.parametrize("name, target", WAYS.values(), ids=WAYS)
def test_a_model_is_shown_nothing_that_git_ignores(ignoring, name, target):
    """Git holds the link, never what stands behind it: a key in an ignored file is no part of the change."""
    from code_intel.review.llm import issues_pass

    _link(ignoring, name, target)
    ignoring.write("a.py", "from kept.b import key\n\n\ndef one():\n    return key() + '!'\n")
    report, prompts = review(ignoring.path), []
    issues_pass(ignoring.path, report, lambda prompt, _model: prompts.append(prompt) or '{"issues": []}')
    assert len(prompts) == 1 and "return key() + '!'" in prompts[0]
    assert "hidden-value" not in prompts[0] + repr(report.to_dict())
    assert any("a file git ignores" in n and name in n for n in report.notes)


@pytest.mark.parametrize("name, target", list(WAYS.values())[:3], ids=list(WAYS)[:3])
def test_a_build_reads_nothing_that_git_ignores_and_names_what_it_left_out(ignoring, name, target):
    _link(ignoring, name, target)
    if name == "n.py":
        ignoring.git("add", name)
    said, graph = _build(ignoring)
    assert "hidden-value" not in repr(list(graph.iter_nodes())) and "a file git ignores" in said
    behind = name if name == "n.py" else "kept/b.py"
    assert behind not in {n.file_path for n in graph.iter_nodes()} and read_file(ignoring.path, behind) is None


def test_only_what_git_ignores_is_left_out_of_the_links_inside(ignoring):
    ignoring.write("held.local.py", INSIDE)
    ignoring.git("add", "-f", "held.local.py")  # its name is ignored, the file is not: git holds it
    ignoring.write("new.txt", INSIDE)  # not committed yet
    inner = GitRepo(ignoring.path / "inner")  # a repository inside, which says itself what it ignores
    inner.write(".gitignore", "off.py\n")
    inner.write("off.py", HIDDEN)
    inner.write("on.py", INSIDE)
    links = {
        "l1.py": "held.local.py", "l2.py": "new.txt", "l3.py": "inner/on.py", "l4.py": "a.py", "l5.py": "absent.py",
        "x1.py": "own.local.py", "x2.py": "inner/off.py", "x3.py": ".git/config", "x4.py": "x1.py", "x5.py": "private/b.py",
    }  # fmt: skip
    for name, target in links.items():
        (ignoring.path / name).symlink_to(target)
    assert leads_out(ignoring.path, [*links, "a.py"]) == ["x1.py", "x2.py", "x3.py", "x4.py", "x5.py"]
    below = ignoring.path / "web"  # a root below the top of the repository
    below.mkdir()
    (below / "l.py").symlink_to("../a.py")
    (below / "x.py").symlink_to("../own.local.py")
    assert leads_out(below, ["l.py", "x.py"]) == ["x.py"]


def test_a_root_that_is_itself_ignored_keeps_its_links_inside(ignoring):
    """A copy of a project in a folder git ignores: git calls every file in it ignored."""
    ignoring.write("private/copy/real.py", INSIDE)
    (ignoring.path / "private/copy/near.py").symlink_to("real.py")
    (ignoring.path / "private/copy/far.py").symlink_to("../b.py")
    assert leads_out(ignoring.path / "private/copy", ["near.py", "real.py"]) == []


def test_many_links_inside_cost_one_git_call(ignoring, monkeypatch):
    from pipeline import scan

    ignoring.write("real/deep/c.py", INSIDE)
    names = [f"l{n}.py" for n in range(20)]
    for n, name in enumerate(names):
        (ignoring.path / name).symlink_to("real/deep/c.py" if n % 2 else "a.py")
    ran, real = [], scan.subprocess.run
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **k: ran.append(a) or real(*a, **k))
    assert leads_out(ignoring.path, ["a.py", *names]) == [] and len(ran) <= 2
    ran.clear()
    assert leads_out(ignoring.path, ["a.py", "kept/b.py"]) == [] and not ran  # without a link: none


def test_a_plan_quotes_nothing_that_git_ignores(ignoring):
    from code_intel.contextpack.plan import Target, _code_step

    for path in ("kept/b.py", "private/b.py"):
        ignoring.write(path, f"def key(strict):\n    if strict == {len(path)}:\n        return 1\n")
    target = Target("kept/b.py:key:Function", "kept/b.py", "key", 1, 3, (), ("strict",), 0, [])
    assert "strict == 9" in _code_step(target, ignoring.path)
    _link(ignoring, "kept", "private")
    assert "strict ==" not in _code_step(target, ignoring.path)


def test_the_notes_for_agents_that_git_ignores_are_not_read(ignoring):
    """They name communities and explain dead code. Found by a walk of the disk, not in a list of git's."""
    from pipeline import community, dead_code

    ignoring.write(".gitignore", "private/\nlocal/AGENTS.md\n")
    for folder, word in (("kept", "ours"), ("local", "hidden-value"), ("private", "hidden-value"), ("new", "ours too")):
        ignoring.write(f"{folder}/AGENTS.md", f"# Notes\n\nLegacy: {word}.\n")
    (ignoring.path / "AGENTS.md").symlink_to("private/AGENTS.md")
    for module in (community, dead_code):
        assert module._load_agents_intents(ignoring.path) == {"kept": "Legacy: ours.", "new": "Legacy: ours too."}


def _repo(path, ignore: str, files: list[str], links: dict[str, str], force: tuple[str, ...] = ()) -> GitRepo:
    repo = GitRepo(path)
    repo.write(".gitignore", ignore)
    for name in files:
        repo.write(name, "x = 1\n")
    for name in force:
        repo.git("add", "-f", name)
    repo.commit("base")
    for name, target in links.items():
        (repo.path / name).symlink_to(target)
    return repo


# What git ignores, the files, the links, those of the links that lead to an ignored file, and the root below the top
ODD = {
    "a name that is a pattern to git": (".env\n", [".env", ":(top)b.py", ":x.py"], {"l.py": ".env", "m.py": ":(top)b.py"}, ["l.py"], ""),
    "a name git takes for a mistake": (".env\n", [".env", ":(foo)b.py"], {"l.py": ".env", "m.py": ":(foo)b.py"}, ["l.py"], ""),
    "a name that takes files out to git": (".env\n", [".env"], {"l.py": ".env", "m.py": ":!x"}, ["l.py"], ""),
    "all but some": ("*\n!*.py\n!.gitignore\n", ["a.py", "secret.txt"], {"l.py": "secret.txt"}, ["l.py"], ""),
    "all but some, below": ("*\n!*.py\n!.gitignore\n", ["web/a.py", "web/s.txt"], {"web/l.py": "s.txt"}, ["l.py"], "web"),
    "all but a folder": ("/*\n!/web\n!.gitignore\nweb/.env\n", ["web/a.py", "web/.env"], {"web/l.py": ".env"}, ["l.py"], "web"),
    "dot names": (".*\n!.gitignore\n", [".env", "a.py"], {"l.py": ".env"}, ["l.py"], ""),
    "a broken link beside": (".env\n", [".env"], {"l.py": ".env", "gone.py": "no/such/file.py"}, ["l.py"], ""),
}


@pytest.mark.parametrize("ignore, files, links, left, below", ODD.values(), ids=ODD)
def test_a_link_to_an_ignored_file_is_left_out_whatever_stands_beside_it(tmp_path, ignore, files, links, left, below):
    repo = _repo(tmp_path / "repo", ignore, files, links, tuple(f for f in files if below and f.endswith("/a.py")))
    names = [n.removeprefix(f"{below}/") for n in links]
    assert leads_out(repo.path / below, names) == left


def test_a_loop_beside_does_not_hide_a_link_to_an_ignored_file(tmp_path):
    repo = _repo(tmp_path / "repo", ".env\n", [".env"], {"l.py": ".env", "loop.py": "loop.py"})
    assert "l.py" in leads_out(repo.path, ["l.py", "loop.py"])


@pytest.mark.parametrize("folder, spelled", [("private", "PRIVATE"), ("priv\u00e9", "prive\u0301")], ids=["case", "unicode"])
def test_another_spelling_of_an_ignored_folder_is_the_same_folder(tmp_path, folder, spelled):
    repo = _repo(tmp_path / "repo", f"{folder}/\n", [f"{folder}/k.py"], {"l.py": f"{spelled}/k.py"})
    if not (repo.path / spelled).is_dir():
        pytest.skip("this disk tells the two spellings apart")
    assert leads_out(repo.path, ["l.py"]) == ["l.py"]
    repo.git("config", "core.ignorecase", "false")  # a repository that came from a disk that tells letter case apart
    assert leads_out(repo.path, ["l.py"]) == ["l.py"]


def test_each_repository_inside_says_itself_what_it_ignores(tmp_path, monkeypatch):
    from pipeline import scan

    inner = _repo(tmp_path / "inner", "off.py\nprivate/\n", ["off.py", "on.py"], {})
    links = {
        "l.py": ".env",
        "s1.py": "sub/off.py",
        "s2.py": "sub/on.py",
        "kept": "sub/private",
        "c1.py": "clone/a.py",
        "c2.py": "copy/a.py",
    }
    repo = _repo(tmp_path / "repo", ".env\ncopy/\n", [".env"], links)
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner.path), "sub")
    repo.write("sub/off.py", "x = 1\n")
    repo.write("sub/private/b.py", "x = 1\n")
    clone, copy = GitRepo(repo.path / "clone"), GitRepo(repo.path / "copy")  # the outer one ignores the second as a whole
    for folder in (clone, copy):
        folder.write("a.py", INSIDE)
    (clone.path / ".git/info/exclude").write_text("a.py\n")
    ran, real = [], scan.subprocess.run
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **k: ran.append(a) or real(*a, **k))
    assert leads_out(repo.path, [*links, "kept/b.py"]) == ["l.py", "s1.py", "kept", "c1.py", "c2.py", "kept/b.py"]
    assert len(ran) == 5  # each repository once for its files, whatever their number, and the outer one for the three inside


@pytest.mark.parametrize(
    "name, value",
    [("GIT_DIR", ".git"), ("GIT_DIR", "{repo}/.git"), ("GIT_INDEX_FILE", ".git/index"), ("GIT_LITERAL_PATHSPECS", "1")],
    ids=["dir", "dir-absolute", "index", "literal"],
)
def test_what_git_sets_for_a_hook_changes_no_answer(tmp_path, monkeypatch, name, value):
    repo = _repo(tmp_path / "repo", ".env\n", [".env", "web/a.py", "web/.env"], {"l.py": ".env", "web/l.py": ".env", "web/on.py": "a.py"})
    monkeypatch.chdir(repo.path)
    monkeypatch.setenv(name, value.format(repo=repo.path))
    assert leads_out(repo.path, ["l.py", "web/on.py"]) == ["l.py"] and leads_out(repo.path / "web", ["l.py", "on.py"]) == ["l.py"]


def test_a_linked_worktree_ignores_as_its_repository_does(tmp_path):
    repo = _repo(tmp_path / "repo", ".env\n", ["a.py"], {})
    repo.git("worktree", "add", "-q", str(tmp_path / "tree"), "-b", "tree")
    (tmp_path / "tree/.env").write_text("x = 1\n")
    (tmp_path / "tree/l.py").symlink_to(".env")
    (tmp_path / "tree/on.py").symlink_to("a.py")
    assert leads_out(tmp_path / "tree", ["l.py", "on.py"]) == ["l.py"]


@pytest.mark.parametrize("refusal", ["exit", "missing"])
def test_a_file_is_read_only_when_git_said_that_it_is_not_ignored(tmp_path, monkeypatch, refusal):
    """No answer is no permission: a repository of another owner, a git that is not there."""
    from pipeline import scan

    repo = _repo(tmp_path / "repo", ".env\n", [".env", "a.py", "AGENTS.md"], {"l.py": ".env", "on.py": "a.py"})
    bare = tmp_path / "folder"  # in no repository: nobody to ask
    bare.mkdir()
    (bare / "a.py").write_text(INSIDE)
    (bare / "AGENTS.md").write_text("# Notes\n")
    (bare / "on.py").symlink_to("a.py")

    def refuses(argv, **_kw):
        if refusal == "missing":
            raise FileNotFoundError("git")
        return scan.subprocess.CompletedProcess(argv, 128, b"", b"fatal")

    assert scan.files_named("AGENTS.md", repo.path) == [repo.path / "AGENTS.md"]
    monkeypatch.setattr(scan.subprocess, "run", refuses)
    scan._top.cache_clear()
    assert leads_out(repo.path, ["l.py", "on.py", "a.py"]) == ["l.py", "on.py"] and scan.files_named("AGENTS.md", repo.path) == []
    assert leads_out(bare, ["on.py"]) == [] and scan.files_named("AGENTS.md", bare) == [bare / "AGENTS.md"]


def test_a_build_takes_source_only_from_files_that_git_holds(tmp_path):
    """The API modules, the flag files, a text that C code includes and a stub are found by a look at the disk."""
    from pipeline.feature_flag_detector import _BE_SCHEMA_FILE, _FE_FLAG_FILE

    front, back = GitRepo(tmp_path / "front"), GitRepo(tmp_path / "back")
    found = {
        front: {
            "packages/app/src/api/x.ts": 'export const getHidden = () => request.get("/v1/hidden")\n',
            _FE_FLAG_FILE: "export const FeatureFlagSchemas = { hidden_flag: z.boolean() }\n",
        },
        back: {
            _BE_SCHEMA_FILE: 'class FlagExperiment(str, Enum):\n    HIDDEN = "hidden_flag"\n',
            "c/cmds.def": "CMD(first)\n",
            "p/m.pyi": "declared: int\n",
        },
    }
    front.write("packages/app/src/a.ts", "export const a = 1\n")
    back.write("p/m.py", INSIDE)
    back.write("p/use.py", "from p.m import declared\n")
    back.write("c/a.c", '#define CMD(f) f,\nstatic int first(void) { return 1; }\nint (*t[])(void) = {\n#include "cmds.def"\n};\n')
    for repo, files in found.items():
        repo.write(".gitignore", "".join(f"/{name}\n" for name in files))
        repo.commit("base")
        for name, text in files.items():
            repo.write(name, text)

    def seen() -> tuple[bool, bool, bool]:
        _, graph = _build(back, "--frontend", str(front.path))
        nodes = list(graph.iter_nodes())
        [use] = [n for n in nodes if n.kind == NodeKind.FILE and n.file_path == "p/use.py"]
        [first] = [n for n in nodes if n.name == "first"]
        unbound = repr((use.metadata or {}).get("unbound_imports"))
        return "hidden" in repr(nodes).lower(), "cmds.def" in repr(first), "declared" not in unbound

    assert seen() == (False, False, False)
    for repo, files in found.items():
        repo.git("add", "-f", *files)
        repo.git("commit", "-qm", "held")
    assert seen() == (True, True, True)


def test_what_reads_many_files_asks_git_once(ignoring, monkeypatch):
    """An answer looked its files up one by one: a second and more in a repository with many links inside."""
    from pipeline import scan
    from search.text_repr import resolve_source_paths

    names = [f"l{n}.py" for n in range(20)]
    for name in names:
        (ignoring.path / name).symlink_to("a.py")
    (ignoring.path / "x.py").symlink_to("own.local.py")
    ran, real = [], scan.subprocess.run
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **k: ran.append(a) or real(*a, **k))
    assert set(resolve_source_paths([*names, "a.py", "x.py"], {"": ignoring.path})) == {*names, "a.py"} and len(ran) == 1


def test_an_update_drops_a_file_that_git_ignores_since_the_build(ignoring):
    """No source file changed, only what git ignores: the update kept the text and said that it had not read it."""
    ignoring.write("late.py", HIDDEN)
    _link(ignoring, "n.py", "late.py")
    ignoring.git("add", "n.py")
    ignoring.git("commit", "-qm", "link")
    assert "hidden-value" in repr(list(_build(ignoring)[1].iter_nodes()))
    ignoring.write(".gitignore", "private/\n*.local.py\n.env\nlate.py\n")
    said, graph = _build(ignoring, "--incremental")
    assert "n.py" in said and "hidden-value" not in repr(list(graph.iter_nodes()))
