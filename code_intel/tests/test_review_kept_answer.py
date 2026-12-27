from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.review import kept_answer, snapshot
from code_intel.review.model import Report
from code_intel.review.snapshot import WORKTREE, resolve_ref, review_cache
from pipeline.repo_files import look_in, noted, noting_reads


@pytest.mark.parametrize(
    "different", ["base", "head", "worktree", "description", "model", "service", "speed", "codex", "version", "rules_off"]
)
def test_an_input_changes_the_key(git_repo, monkeypatch, different):
    repo = git_repo("review-key")
    repo.write("code.py", "value = 0\n")
    repo.commit("start")
    repo.write("code.py", "value = 1\n")
    repo.commit("change")
    repo.write("nearby.py", "flag = 1\n")
    repo.commit("another")
    base, head = (resolve_ref(repo.path, ref) for ref in ("HEAD~2", "HEAD~1"))
    model, says = "model", "what the author said"
    effective = ["version", "service", "speed"]
    monkeypatch.setattr(kept_answer, "_codex", lambda: effective)
    monkeypatch.setattr(kept_answer, "_version", lambda: "ours")
    if different == "worktree":
        head = WORKTREE
    first = kept_answer.key(repo.path, Report(base, head, base, head), model, says)
    assert first is not None
    rules_off = ()
    if different == "rules_off":
        rules_off = ("removed-still-referenced",)
    elif different == "base":
        base = head
    elif different == "head":
        head = resolve_ref(repo.path, "HEAD")
    elif different == "worktree":
        repo.write("nearby.py", "flag = 2\n")
    elif different == "description":
        says += "."
    elif different == "model":
        model += "2"
    elif different == "version":
        monkeypatch.setattr(kept_answer, "_version", lambda: "new")
    else:
        effective[["codex", "service", "speed"].index(different)] += "2"
    changed = kept_answer.key(repo.path, Report(base, head, base, head), model, says, rules_off=rules_off)
    assert changed is not None and changed != first


def test_two_writers_publish_one_whole_answer_and_an_unnoted_answer_is_never_read(git_repo):
    repo = git_repo("review-writers")
    cache, key = review_cache(repo.path), "a" * 64
    answer = {"cacheable": "c" * 64, "steps": 1, "issues": [], "certain": [], "uses": [], "cache_inputs": [{}, {}]}
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: kept_answer.write(repo.path, cache, key, answer), range(2)))
    paths = list(cache.iterdir())
    assert len(paths) == 1
    read = kept_answer.read(repo.path, cache, key)
    assert read is not None and read[0] == answer
    other = "b" * 64
    (cache / f"answer-{other}.json").write_bytes(paths[0].read_bytes())
    assert kept_answer.read(repo.path, cache, other) is None


@pytest.mark.parametrize(
    "state", [{"cacheable": ""}, {"steps": 0}, {"open": ["graph"]}, {"left": "cut"}, {"unread": {"file": "cut"}}, {"problems": ["stopped"]}]
)
def test_an_incomplete_answer_is_never_kept(git_repo, state):
    repo = git_repo("review-unfinished")
    cache = review_cache(repo.path)
    answer = {"cacheable": "c" * 64, "steps": 1, "issues": [], "certain": [], "uses": [], "cache_inputs": [{}, {}]}
    kept_answer.write(repo.path, cache, "a" * 64, answer | state)
    assert not cache.exists()


@pytest.mark.parametrize("external", [True, False], ids=["external install", "vendored in a commit"])
def test_only_external_dependency_changes_invalidate_the_answer_and_graph(git_repo, tmp_path, monkeypatch, external):
    repo = git_repo("review-looked-in")
    repo.write("app.py", "value = 1\n")
    repo.write("vendor/dependency/package.json", '{"exports":"./before.js"}')
    repo.commit("a tracked dependency")
    external_folder = tmp_path / "installed"
    external_folder.mkdir()
    (external_folder / "package.json").write_text('{"exports":"./before.js"}')

    @noting_reads
    def recorded(root):
        noted().root = root
        assert look_in(external_folder if external else root / "vendor/dependency", fixed=False)
        return noted()

    builds = []

    def derive(_repo, _sha, root, *_args):
        notes = recorded(root)
        builds.append(notes)
        return KnowledgeGraph(), notes

    monkeypatch.setattr(snapshot, "_derive", derive)
    cache = review_cache(repo.path)
    key = "a" * 64
    original = resolve_ref(repo.path, "HEAD")
    with snapshot.SnapshotBuilder(repo.path, cache) as builder:
        builder.at(original)
        builder.at(original)
    answer = {"cacheable": "c" * 64, "steps": 1, "issues": [], "certain": [], "uses": [], "cache_inputs": [builds[0].to_json(), {}]}
    kept_answer.write(repo.path, cache, key, answer)
    assert len(builds) == 1
    assert kept_answer.read(repo.path, cache, key) is not None
    (external_folder / "package.json").write_text('{"exports":"./after.js"}')
    repo.write("vendor/dependency/package.json", '{"exports":"./after.js"}')
    repo.commit("a different vendor directory checked out")
    assert (kept_answer.read(repo.path, cache, key) is None) == external
    with snapshot.SnapshotBuilder(repo.path, cache) as builder:
        builder.at(original)
    assert len(builds) == 1 + external
