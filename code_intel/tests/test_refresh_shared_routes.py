"""One route node stands for every file that declares its route: one Activity per activity name, one Endpoint per
method and path. Each declaring file adds its own ROUTES_TO edge, into its own handler, and the node belongs to one of
those files. A refresh that re-reads that file (edited, or re-checked because it imports an edited module) dropped the
node's edges and found again only the one that file declares, so the other files' handlers lost their route until the
next full build. A refresh now reads those files for routes too, and a Temporal or Ray route a changed file no longer
declares on its handler goes, as in a full build."""

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, StepResult, run_replay

ACTIVITY = "activity:send_report"
HEALTH = "endpoint:GET:/health"


def _worker(name: str, *, routed: bool = True, extra: str = "") -> str:
    decorator = '@activity.defn(name="send_report")\n' if routed else ""
    return (
        f"from temporalio import activity\n\nfrom jobs.fmt_{name} import fmt_{name}\n\n\n{decorator}"
        f"def send_report_{name}(text: str) -> str:\n    return fmt_{name}(text)\n{extra}"
    )


def _service(name: str, *, routed: bool = True, extra: str = "") -> str:
    decorator = '@app.get("/health")\n' if routed else ""
    return (
        f"from fastapi import FastAPI\n\nfrom svc_{name}.util import ok_{name}\n\napp = FastAPI()\n\n\n{decorator}"
        f"def health_{name}() -> bool:\n    return ok_{name}()\n{extra}"
    )


def _files(name: str, *, routed: bool = True, extra: str = "", comment: str = "") -> dict[str, str]:
    return {
        f"jobs/fmt_{name}.py": f"def fmt_{name}(text: str) -> str:\n    return text.upper()\n{comment}",
        f"jobs/worker_{name}.py": _worker(name, routed=routed, extra=extra),
        f"svc_{name}/__init__.py": "",
        f"svc_{name}/util.py": f"def ok_{name}() -> bool:\n    return True\n{comment}",
        f"svc_{name}/app.py": _service(name, routed=routed, extra=extra),
    }


def _writer(*parts: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for files in parts:
            for path, text in files.items():
                repo.write(path, text)

    return write


HELPER = "\n\ndef helper() -> int:\n    return 2\n"


def _route_diff(step: StepResult) -> list[str]:
    """The route edges and route node ids one build has and the other lacks. Which declaring file a shared node is
    filed under (its file and line) is not compared: a full build files it under one of them as arbitrarily."""
    diff = step.diff
    out = [
        f"{side} {k[0]} -> {k[1]}"
        for side, keys in (("lost", diff.missing_edges), ("stale", diff.stale_edges))
        for k in keys
        if k[2] == "ROUTES_TO"
    ]
    full_ids, refreshed_ids = ({k[0] for k in keys} for keys in (diff.missing_nodes, diff.stale_nodes))
    out += [f"lost node {i}" for i in full_ids - refreshed_ids if i in (ACTIVITY, HEALTH)]
    out += [f"stale node {i}" for i in refreshed_ids - full_ids if i in (ACTIVITY, HEALTH)]
    return sorted(out)


def test_every_file_declaring_a_shared_route_keeps_its_edge_through_refreshes(tmp_path: Path) -> None:
    steps = run_replay(
        tmp_path,
        [
            ("routes", _writer({"jobs/__init__.py": ""}, _files("a"), _files("b"))),
            ("comment_a_dep", _writer(_files("a", comment="# fixed\n"))),
            ("comment_b_dep", _writer(_files("b", comment="# fixed\n"))),
            ("edit_a", _writer(_files("a", extra=HELPER))),
            ("drop_a", _writer(_files("a", routed=False))),
            ("back_a", _writer(_files("a"))),
            ("drop_b_activity", _writer({"jobs/worker_b.py": _worker("b", routed=False)})),
        ],
    )
    assert all(step.incremental_path_taken for step in steps[1:])  # the first step adds too many files to refresh
    assert {step.name: sorted(_route_diff(step)) for step in steps if _route_diff(step)} == {}
    routes = {(e.source_id, e.target_id) for e in steps[1].incremental.get_edges(edge_type=EdgeType.ROUTES_TO)}
    assert {(ACTIVITY, f"jobs/worker_{n}.py:send_report_{n}:Function") for n in "ab"} <= routes
    assert {(HEALTH, f"svc_{n}/app.py:health_{n}:Function") for n in "ab"} <= routes
