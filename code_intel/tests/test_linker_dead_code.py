"""The linker as C dead code's oracle (eval/linker_dead_code.py): a compiled function is dead when every link that holds
its object removed it, and a graph's dead flags are graded against that, apart from functions the build never
compiled. Planted dead code lands only in compiled files, as a patch the oracle's build can apply."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.hermetic_git import GIT_SETTINGS
from eval.linker_dead_code import load_truth, plant, score

pytestmark = pytest.mark.measuring


def _row(name: str, line: int, obj: str, links: dict[str, str], file: str = "src/a.c", own_section: bool = True) -> dict:
    return {"object": obj, "name": name, "binding": "local", "file": file, "line": line, "section": f".text.{name}",
            "per_function_section": own_section, "links": links}  # fmt: skip


def _functions(tmp_path, rows: list[dict]):
    path = tmp_path / "functions.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_dead_means_removed_by_every_link_that_holds_a_copy(tmp_path) -> None:
    path = _functions(
        tmp_path,
        [
            _row("gone", 3, "a.o", {"srv.roots": "removed", "cli.roots": "absent", "srv.shipped": "kept"}),
            # a header's static inline function: one copy per object, alive if any link keeps one
            _row("inl", 9, "a.o", {"srv.roots": "removed"}, file="src/h.h"),
            _row("inl", 9, "b.o", {"srv.roots": "kept"}, file="src/h.h"),
            _row("unlinked", 5, "t.o", {"srv.roots": "absent"}),
            _row("plain", 7, "a.o", {"srv.roots": "removed"}, own_section=False),
        ],
    )
    roots = load_truth(path, "roots")
    assert [(c.name, c.dead) for cs in roots.values() for c in cs] == [("gone", True), ("inl", False)]
    assert [c.dead for c in load_truth(path, "shipped")[("src/a.c", "gone")]] == [False]


def _graph(statuses: dict[str, tuple[int, str]]) -> KnowledgeGraph:
    g = KnowledgeGraph()
    for name, (line, status) in statuses.items():
        meta = {"language": "c", "dead_status": status}
        path = "vendor/x.c" if name == "elsewhere" else "src/a.c"
        g.add_node(
            Node(
                id=f"{path}:{name}:Function",
                name=name,
                kind=NodeKind.FUNCTION,
                file_path=path,
                start_line=line,
                end_line=line + 2,
                metadata=meta,
            )
        )
    return g


def test_flags_are_graded_against_the_compiled_functions_and_the_rest_counted_apart(tmp_path) -> None:
    path = _functions(
        tmp_path,
        [
            _row("dead_found", 3, "a.o", {"p.roots": "removed"}),
            _row("dead_missed", 10, "a.o", {"p.roots": "removed"}),
            _row("wrongly_flagged", 20, "a.o", {"p.roots": "kept"}),
            _row("alive", 30, "a.o", {"p.roots": "kept"}),
        ],
    )
    graph = _graph(
        {
            "dead_found": (3, "dead"),
            "dead_missed": (9, "alive"),  # the definition starts a line above its name: `static int\ndead_missed(..)`
            "wrongly_flagged": (20, "dead"),
            "alive": (30, "alive"),
            "elsewhere": (1, "dead"),  # a file the build did not compile
        }
    )
    report = score(path, graph)
    assert (report["true_positives"], report["false_positives"], report["precision"], report["recall"]) == (1, 1, 0.5, 0.5)
    assert report["missed_by_status"] == {"alive": 1}
    assert report["flagged_ungraded_by_dir"] == {"vendor": 1}


def test_a_vendored_library_is_left_ungraded_when_its_own_objects_are_not_scanned(tmp_path) -> None:
    # redis links deps/hiredis as an archive the job does not scan, so a hiredis header's static inline function shows
    # only its copies in redis's own objects, removed there, while hiredis's own code calls it
    rows = [_row("elsewhere", 1, "a.o", {"p.roots": "removed"}, file="vendor/x.c"), _row("dead_found", 3, "a.o", {"p.roots": "removed"})]
    graph = _graph({"elsewhere": (1, "alive"), "dead_found": (3, "dead")})
    assert score(_functions(tmp_path, rows), graph)["missed_by_status"] == {"alive": 1}
    report = score(_functions(tmp_path, rows), graph, skip=("vendor",))
    assert (report["recall"], report["missed_by_status"], report["skipped"]) == (1.0, {}, 1)


def test_plants_go_into_compiled_files_and_make_a_patch_the_build_applies(tmp_path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.c").write_text("int main(void) { return 0; }\n")
    (repo / "src" / "b.c").write_text("int b(void) { return 1; }\n")
    (repo / "tools").mkdir()
    (repo / "tools" / "gen.c").write_text("int gen(void) { return 2; }\n")
    planted = plant(repo, tmp_path / "copy", ["src/a.c", "src/b.c"], count=13)
    assert len(planted) == 13 and {p["file"] for p in planted} == {"src/a.c", "src/b.c"}
    assert {p["shape"] for p in planted} == {"static", "chain", "cycle", "global", "value_in_dead", "table_in_dead", "macro_only"}
    text = (tmp_path / "copy" / "src" / "a.c").read_text()
    assert all(p["name"] in (tmp_path / "copy" / p["file"]).read_text() for p in planted) and text.startswith("int main")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS}
    check = subprocess.run(
        ["git", "apply", "--check", str(tmp_path / "copy.plants.patch")], cwd=repo, capture_output=True, text=True, env=env
    )
    assert check.returncode == 0, check.stderr
    assert json.loads((tmp_path / "copy.plants.json").read_text()) == planted
