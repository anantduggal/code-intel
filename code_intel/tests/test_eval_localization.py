"""eval/localization: LocAgent-compatible gold, folding and Acc@k, patch-derived gold, and a run on the shop fixture."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from code_intel.tests.shop_fixture import build_shop_repo

pytestmark = pytest.mark.measuring

_EVAL_DIR = Path(__file__).resolve().parents[2] / "eval" / "localization"


_HARNESS = {p.stem for p in _EVAL_DIR.glob("*.py")}  # its scripts import each other by these flat names


def _load(name: str):
    """A harness script as a module, leaving sys.path and sys.modules as they were: the harness's flat module names
    (pipeline.py) would otherwise replace the repo's packages (pipeline/) for every test after this one.

    Modules of those names are set aside while it loads, so the script imports its own siblings: another harness's
    ``run`` (eval/agent_ab, imported by its tests on the same worker) is not this one's."""
    path, before = list(sys.path), {k: sys.modules.pop(k) for k in _HARNESS if k in sys.modules}
    sys.path.insert(0, str(_EVAL_DIR))
    try:
        spec = importlib.util.spec_from_file_location(name, _EVAL_DIR / f"{name}.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = path
        for key in _HARNESS:
            sys.modules.pop(key, None)
        sys.modules.update(before)


metrics = _load("metrics")


def test_gold_strips_init_to_its_class_and_dedupes():
    gold = metrics.gold_from_edit_functions(["a/x.py:C.__init__", "a/x.py:C.run", "a/x.py:C", "a/y.py:f"])
    assert gold.files == ["a/x.py", "a/y.py"]
    assert gold.modules == ["a/x.py:C", "a/y.py:f"]
    assert gold.funcs == ["a/x.py:C", "a/x.py:C.run", "a/y.py:f"]


def test_fold_keeps_first_occurrence_and_folds_constructors():
    ranked = metrics.fold(
        [
            "a/x.py:C.__init__:Method",
            "a/y.py:f:Function",
            "a/x.py:C:Class",  # the same function as C.__init__: counted once, at rank 1
            "a/z.py:z.py:File",
            "a/x.py:C.run:Method",
        ]
    )
    assert ranked["file"] == ["a/x.py", "a/y.py", "a/z.py"]
    assert ranked["module"] == ["a/x.py:C", "a/y.py:f"]
    assert ranked["func"] == ["a/x.py:C", "a/y.py:f", "a/x.py:C.run"]


def test_multi_language_golds_keep_a_constructor_apart_from_its_class():
    gold = metrics.gold_from_edit_functions(["a/x.py:C.__init__", "a/x.py:C"], constructors_as_class=False)
    assert gold.funcs == ["a/x.py:C.__init__", "a/x.py:C"]
    ranked = metrics.fold(["a/x.py:C:Class", "a/x.py:C.__init__:Method"], constructors_as_class=False)
    assert ranked["func"] == ["a/x.py:C", "a/x.py:C.__init__"]


def test_fold_writes_rust_trait_impls_and_containers_as_the_golds_do():
    ranked = metrics.fold(
        [
            "src/lib.rs:<ArrayVec as Fill>.fill:Method",
            "src/lib.rs:<Foo<T> as a::Trait<U>>.m:Method",
            "src/lib.rs:Fill:Interface",
            "src/kind.rs:Kind:Enum",
            "web/ui.tsx:useCounter:Hook",
            "web/ui.tsx:Button:Component",
            "web/ui.tsx:Size:TypeAlias",  # no gold entity
            "src/lib.rs:ArrayVec.push:Method",
        ]
    )
    assert ranked["func"] == [
        "src/lib.rs:ArrayVec.fill",
        "src/lib.rs:Foo.m",
        "src/lib.rs:Fill",
        "src/kind.rs:Kind",
        "web/ui.tsx:useCounter",
        "web/ui.tsx:Button",
        "src/lib.rs:ArrayVec.push",
    ]
    assert ranked["module"] == [
        "src/lib.rs:ArrayVec",
        "src/lib.rs:Foo",
        "src/lib.rs:Fill",
        "src/kind.rs:Kind",
        "web/ui.tsx:useCounter",
        "web/ui.tsx:Button",
    ]


def test_acc_at_k_needs_min_gold_k_hits_and_skips_an_empty_gold():
    assert metrics.acc_at_k([1, 7], 5) == 0.0
    assert metrics.acc_at_k([1, 7], 1) == 1.0  # one slot, one gold item in it
    assert metrics.acc_at_k([None], 10) == 0.0
    assert metrics.acc_at_k([], 10) is None
    assert metrics.all_gold_at_k([1, 11], 10) == 0.0
    assert metrics.reciprocal_rank([None, 4]) == 0.25


def test_paired_bootstrap_is_seeded_and_paired():
    a, b = [1.0, 1.0, 0.0, 1.0], [0.0, 1.0, 0.0, 0.0]
    assert metrics.paired_bootstrap(a, b) == metrics.paired_bootstrap(a, b)
    assert metrics.paired_bootstrap(a, a) == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError):
        metrics.paired_bootstrap(a, b[:2])


_PATCH = """diff --git a/pkg/m.py b/pkg/m.py
--- a/pkg/m.py
+++ b/pkg/m.py
@@ -1,3 +1,4 @@
 import os
+import sys

 X = 1
@@ -10,6 +11,6 @@ class K:
     def a(self):
-        return 1
+        return 2

     def b(self):
         pass
@@ -19,3 +20,6 @@
 def top():
     x = 1
+    y = 2
     return x
+def added():
+    pass
diff --git a/pkg/new.py b/pkg/new.py
--- /dev/null
+++ b/pkg/new.py
@@ -0,0 +1,2 @@
+def fresh():
+    pass
"""


def test_the_sign_test_is_exact_and_two_sided():
    assert metrics.sign_test(3, 0) == 0.25  # 2 * (1/2)^3
    assert metrics.sign_test(9, 1) == 2 * (1 + 10) / 2**10
    assert metrics.sign_test(4, 4) == 1.0
    assert metrics.sign_test(0, 0) == 1.0


def test_few_discordant_tasks_are_judged_by_the_sign_test_many_by_the_bootstrap():
    few = metrics.paired_test([1, 1, 1, 0], [0, 0, 0, 0])
    assert (few.method, few.won, few.lost, few.p) == ("sign", 3, 0, 0.25)
    many = metrics.paired_test([1] * 12 + [0] * 8, [0] * 20)
    assert (many.method, many.won, many.lost) == ("bootstrap", 12, 0)
    assert 0 < many.p < 0.001  # every resample favours a, and the estimate never claims p = 0
    assert many.lo > 0


def test_holm_judges_the_primary_metrics_together():
    assert metrics.holm({"func@5": 0.01, "file@5": 0.04}) == {"func@5": 0.02, "file@5": 0.04}
    assert metrics.holm({"func@5": 0.03, "file@5": 0.02}) == {"file@5": 0.04, "func@5": 0.04}  # never below a smaller p's


def test_gold_from_a_patch_takes_existing_innermost_definitions():
    defs = {"pkg/m.py": [("K", 9, 16), ("K.a", 10, 11), ("K.b", 13, 14), ("top", 19, 21)]}
    gold = metrics.gold_from_patch(_PATCH, lambda path: defs.get(path, []))
    # line 11 is deleted inside K.a (the innermost, not K; its replacement line adds nothing); a line is inserted
    # between two lines of top; the import at the top, the function added after the end of top and the new file
    # count for nothing
    assert gold.funcs == ["pkg/m.py:K.a", "pkg/m.py:top"]
    assert gold.files == ["pkg/m.py"]


def test_the_harness_script_runs_the_code_it_stands_in(tmp_path):
    """Its own name, pipeline.py, must not stand for the package that ``search`` imports: it would then take
    code-intel for missing and answer with the install on PATH (here: none)."""
    env = {"PATH": str(tmp_path), "PYTHONPATH": str(_EVAL_DIR.parents[1])}
    cmd = [sys.executable, str(_EVAL_DIR / "pipeline.py"), "--help"]
    proc = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_run_as_a_script_loads_a_prebuilt_graph_whose_pickle_names_the_repos_pipeline_package(tmp_path):
    """Run as a script, the harness's folder is first on sys.path, and its pipeline.py must not stand for the repo's
    ``pipeline`` package: a graph.pickle from ``code-intel build`` holds a SymbolTable (pipeline.symbol_table)."""
    sources = tmp_path / "sources"
    _, index_dir, _ = build_shop_repo(sources / "abc123")
    (tmp_path / "graphs" / "abc123").mkdir(parents=True)
    shutil.copy(index_dir / "graph.pickle", tmp_path / "graphs" / "abc123" / "graph.pickle")
    tasks = tmp_path / "tasks.jsonl"
    tasks.write_text(
        json.dumps(
            {
                "instance_id": "shop-1",
                "repo": "example/shop",
                "base_commit": "abc123",
                "problem_statement": "Cancelling an order that already shipped succeeds: OrderService.cancel should refuse it.",
                "edit_functions": ["shop/orders.py:OrderService.cancel"],
            }
        )
    )
    root = _EVAL_DIR.parents[1]
    out = tmp_path / "result.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_EVAL_DIR / "run.py"),
            "--tasks",
            str(tasks),
            "--graphs",
            str(tmp_path / "graphs"),
            "--sources",
            str(sources),
            "--work",
            str(tmp_path / "work"),
            "--out",
            str(out),
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(out.read_text())["summary"]["func@10"]["n"] == 1


def test_a_run_scores_each_task_on_its_sets_gold_or_else_its_patch_and_compares_with_a_baseline(tmp_path):
    run = _load("run")
    sources = tmp_path / "sources"
    root, index_dir, _ = build_shop_repo(sources / "abc123")
    graphs = tmp_path / "graphs" / "abc123"
    graphs.mkdir(parents=True)
    shutil.copy(index_dir / "graph.pickle", graphs / "graph.pickle")
    tasks = tmp_path / "tasks.jsonl"
    rows = [
        {
            "instance_id": "shop-1",
            "repo": "example/shop",
            "base_commit": "abc123",
            "problem_statement": "Cancelling an order that already shipped succeeds: OrderService.cancel should refuse it "
            "and tell the customer that a shipped order cannot be cancelled any more.",
            "edit_functions": ["shop/orders.py:OrderService.cancel"],
        },
        {
            "instance_id": "shop-2",
            "repo": "example/shop",
            "base_commit": "abc123",
            "problem_statement": "find_order raises KeyError for a missing order but callers expect None back; return None "
            "when the order store has no order with that id instead of raising.",
            "patch": "--- a/shop/orders.py\n+++ b/shop/orders.py\n@@ -20,4 +20,4 @@\n     order = store.get(order_id)\n"
            '     if order is None:\n-        raise KeyError("order not found in the order store")\n+        return None\n'
            "     return order\n",
        },
    ]
    tasks.write_text("\n".join(json.dumps(r) for r in rows))
    out = tmp_path / "result.json"
    args = ["--tasks", str(tasks), "--graphs", str(tmp_path / "graphs"), "--sources", str(sources)]
    assert run.main([*args, "--work", str(tmp_path / "work"), "--out", str(out)]) == 0
    result = json.loads(out.read_text())
    assert result["tasks"]["shop-1"]["gold_source"] == "edit_functions"
    assert result["tasks"]["shop-2"]["gold"]["funcs"] == ["shop/orders.py:find_order"]
    assert result["tasks"]["shop-2"]["gold_source"] == "patch"
    for task in result["tasks"].values():
        assert task["metrics"]["func@10"] == 1.0
    assert result["summary"]["func@10"] == {"mean": 1.0, "hits": 2, "n": 2}
    again = tmp_path / "again.json"
    assert run.main([*args, "--work", str(tmp_path / "work"), "--out", str(again), "--baseline", str(out)]) == 0

    def ranks(path: Path) -> dict:
        return {k: v["ranks"] for k, v in json.loads(path.read_text())["tasks"].items()}

    assert ranks(again) == ranks(out)  # the second run reuses the indexes and ranks the same


def test_a_task_whose_code_cannot_be_checked_out_counts_as_a_miss(tmp_path):
    run = _load("run")
    tasks = tmp_path / "tasks.jsonl"
    row = {"instance_id": "gone-1", "repo": "example/gone", "base_commit": "deadbeef", "problem_statement": "x", "patch": ""}
    tasks.write_text(json.dumps(row))
    out = tmp_path / "result.json"
    argv = ["--tasks", str(tasks), "--repos", str(tmp_path / "no-clones"), "--work", str(tmp_path / "work")]
    assert run.main([*argv, "--out", str(out)]) == 0
    result = json.loads(out.read_text())
    assert result["tasks"]["gone-1"]["gold_source"] == "build failed"
    assert result["summary"]["file@5"] == {"mean": 0.0, "hits": 0, "n": 1}


def test_a_build_slower_than_its_timeout_counts_as_a_miss(tmp_path):
    run = _load("run")
    clone = tmp_path / "clones" / "example__tiny"
    clone.mkdir(parents=True)
    (clone / "tiny.py").write_text("def f():\n    return 1\n")
    git = ["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "tiny"]):
        subprocess.run([*git, *args], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    tasks = tmp_path / "tasks.jsonl"
    row = {
        "instance_id": "slow-1",
        "repo": "example/tiny",
        "base_commit": sha,
        "problem_statement": "f returns 1",
        "edit_functions": ["tiny.py:f"],
    }
    tasks.write_text(json.dumps(row))
    out = tmp_path / "result.json"
    argv = ["--tasks", str(tasks), "--repos", str(tmp_path / "clones"), "--work", str(tmp_path / "work")]
    assert run.main([*argv, "--build-timeout", "0.01", "--out", str(out)]) == 0  # no interpreter starts in 10 ms
    result = json.loads(out.read_text())
    assert result["tasks"]["slow-1"]["gold_source"] == "build failed"
    assert result["summary"]["func@10"] == {"mean": 0.0, "hits": 0, "n": 1}


def test_a_typescript_task_is_built_as_a_frontend_and_scored_on_its_own_paths(tmp_path):
    run = _load("run")
    clone = tmp_path / "clones" / "example__web"
    (clone / "src").mkdir(parents=True)
    (clone / "src" / "env.ts").write_text(
        'export class DefaultEnvironment {\n  getLogGroupName(): string { return ""; }\n}\n'
        "export function assumeRole(seconds: number) { return seconds; }\n"
    )
    git = ["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "web"]):
        subprocess.run([*git, *args], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    tasks = tmp_path / "tasks.jsonl"
    row = {
        "instance_id": "web-1",
        "repo": "example/web",
        "base_commit": sha,
        "language": "tsjs",
        "problem_statement": "DefaultEnvironment getLogGroupName returns an empty log group name",
        "edit_functions": ["src/env.ts:DefaultEnvironment.getLogGroupName"],
        "gold_files": ["src/env.ts", "src/index.ts"],  # index.ts: edited outside every function, gold at file level
    }
    tasks.write_text(json.dumps(row))
    out = tmp_path / "result.json"
    argv = ["--tasks", str(tasks), "--repos", str(tmp_path / "clones"), "--work", str(tmp_path / "work")]
    assert run.main([*argv, "--out", str(out)]) == 0
    task = json.loads(out.read_text())["tasks"]["web-1"]
    assert task["gold_source"] != "build failed"
    assert task["ranks"]["file"] == [1, None]  # by its path in the repository, not "frontend/src/env.ts"
    assert task["ranks"]["func"][0] <= 2
    (clone / "frontend").mkdir()
    (clone / "frontend" / "app.ts").write_text("export const app = 1;\n")
    assert run.unmounted("frontend/frontend/app.ts:app:Constant", clone) == "frontend/app.ts:app:Constant"
    assert run.unmounted("frontend/app.ts:app:Constant", clone) == "frontend/app.ts:app:Constant"  # a real path


_SHOP_ISSUE = (
    "Cancelling an order that already shipped succeeds: OrderService.cancel should refuse it\n"
    "and tell the customer that a shipped order cannot be cancelled any more."
)
# The A/B harness's prompt around an issue: a preamble, the question with an "Issue:" line, then the answer rules.
_PROMPT = (
    "You are answering a question about the code in the current directory. Do not modify any files.\n\n"
    "Question: Below is an issue filed against this repository. Which existing functions or methods must a fix "
    f"change?\n\nIssue:\n\n{_SHOP_ISSUE}\n\nRank up to 10 candidates, the most likely first.\n\n"
    'When you are done, end your reply with exactly one fenced JSON block: {"answer": [...]}'
)


def test_a_harness_script_imports_its_own_siblings_over_a_namesake_another_test_imported():
    saved, decoy = sys.modules.get("run"), types.ModuleType("run")  # as eval/agent_ab's run.py, imported by its tests
    sys.modules["run"] = decoy
    try:
        pipeline = _load("pipeline")  # pipeline.py: from run import TOP_K, ...
        assert pipeline.TOP_K == _load("run").TOP_K
        assert sys.modules["run"] is decoy  # left as it was
    finally:
        sys.modules.pop("run", None)
        if saved is not None:
            sys.modules["run"] = saved


def test_loading_the_harness_leaves_the_repos_pipeline_package_importable():
    _load("pipeline")
    spec = importlib.util.find_spec("pipeline")
    assert spec is not None and spec.submodule_search_locations  # the package, not eval/localization/pipeline.py
    assert str(_EVAL_DIR) not in sys.path


def test_the_pipeline_reads_the_issue_out_of_a_harness_prompt():
    pipeline = _load("pipeline")
    assert pipeline.issue_text(_PROMPT) == _SHOP_ISSUE
    assert pipeline.issue_text("no issue line here\n") == "no issue line here"


def test_the_retrieval_pipeline_answers_folded_functions_with_no_llm_call(tmp_path, capsys):
    pipeline = _load("pipeline")
    root, _, _ = build_shop_repo(tmp_path / "shop")
    prompt, out = tmp_path / "prompt.txt", tmp_path / "answer.json"
    prompt.write_text(_PROMPT)
    argv = ["--repo", str(root), "--prompt-file", str(prompt), "--out", str(out), "--arm", "R", "--model", "none"]
    assert pipeline.main(argv) == 0
    doc = json.loads(out.read_text())
    assert doc["llm_calls"] == 0
    assert not any(doc["usage"][k] for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    assert doc["answer"][0] == "shop/orders.py:OrderService.cancel"
    assert len(doc["answer"]) <= pipeline.ANSWER
    assert all(":" in item for item in doc["answer"])
    assert pipeline.main(["--version"]) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == 1
    with pytest.raises(SystemExit):  # the re-rank arm is another pipeline
        pipeline.main([*argv[:-4], "--arm", "RL", "--model", "none"])
