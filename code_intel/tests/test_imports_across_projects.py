"""A package that lies in several projects of a repository (PEP 420) is found as Python finds it.

Every function that is the end of a call returns the file it stands in, so Python itself says where each import leads: the
example runs with the projects' folders on its path, and the graph has to name the same files."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph

HERE = "def {}():\n    return __file__\n"
#: What stands in ``tele``, which no project gives an ``__init__.py``; ``tele/out`` and ``tele/out/proto`` have none either
PARTS = {
    "api": {"tele/trace/__init__.py": HERE.format("tracer"), "tele/context.py": HERE.format("attach")},
    "sdk": {"tele/sdk/__init__.py": HERE.format("start"), "tele/sdk/trace.py": HERE.format("tracer")},
    "out/grpc": {"tele/out/proto/grpc/__init__.py": HERE.format("send"), "tele/out/proto/grpc/wire.py": HERE.format("channel")},
    "out/common": {"tele/out/proto/common/__init__.py": HERE.format("encode")},
}
#: The body of each function that uses an import, and the statement above it
USES = {
    "names": ("from tele import context, trace", "return trace.tracer()"),
    "second_name": ("from tele import context, trace", "return context.attach()"),
    "renamed": ("from tele import trace as t", "return t.tracer()"),
    "in_it": ("from tele.trace import tracer", "return tracer()"),
    "whole": ("import tele.sdk.trace as sdk_trace", "return sdk_trace.tracer()"),
    "package": ("from tele.sdk import start", "return start()"),
    "module_of_package": ("from tele.sdk import trace as inner", "return inner.tracer()"),
    "below_a_gap": ("from tele.out.proto.common import encode", "return encode()"),
    "name_below_a_gap": ("from tele.out.proto import common", "return common.encode()"),
    "long_name": ("from tele.out.proto.grpc.wire import channel as local_channel", "return local_channel()"),
    "short_name": ("from grpc import channel", "return channel()"),
}
USER = (
    "\n".join(dict.fromkeys(s for s, _ in USES.values())) + "".join(f"\n\n\ndef {n}():\n    {body}" for n, (_, body) in USES.items()) + "\n"
)
BUILD = '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
SETUP = "from pathlib import Path\n\nfrom setuptools import setup\n\nPath(__file__).with_name('ran').touch()\nsetup(package_dir={'': 'python'})\n"
#: How a project says where its packages stand: the settings file, and that folder
LAYOUTS = {
    "src": ({"pyproject.toml": BUILD}, "src"),
    "setup.cfg": ({"setup.cfg": "[options]\npackage_dir =\n    = python\n"}, "python"),
    "setup.py, which is never run": ({"setup.py": SETUP}, "python"),
}


def _repository(settings: dict[str, str], folder: str) -> dict[str, str]:
    files = {f"{project}/{name}": text for project in PARTS for name, text in settings.items()}
    return files | {f"{project}/{folder}/{path}": text for project, parts in PARTS.items() for path, text in parts.items()}


def _python_says(root: Path, folders: list[str], module: str, outside: Path) -> dict[str, str]:
    """Each function of USES -> the file its call ends in, by running it."""
    outside.mkdir()
    (outside / "grpc.py").write_text(HERE.format("channel"))
    code = (
        f"import importlib, json; m = importlib.import_module({module!r}); print(json.dumps({{n: getattr(m, n)() for n in {list(USES)}}}))"
    )
    path = [str(root / folder) for folder in folders] + [str(outside)]
    run = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path[:0] = {path!r}; {code}"], capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 0, run.stderr
    return {
        name: Path(file).relative_to(root).as_posix() if Path(file).is_relative_to(root) else ""
        for name, file in json.loads(run.stdout).items()
    }


def _graph_says(graph: KnowledgeGraph, user: str) -> dict[str, str]:
    """The same by the graph, of calls that it is sure of; a call that leaves the repository has none."""
    found = {}
    for name in USES:
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{user}:{name}:Function")
        found[name] = ", ".join(sorted(e.target_id.split(":")[0] + ("" if e.confidence == 1.0 else f" at {e.confidence}") for e in calls))
    return found


@pytest.mark.parametrize("user", ["sdk", "out/grpc", "api"])
@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_import_leads_where_python_goes(tmp_path: Path, layout: str, user: str) -> None:
    """From a project with a part of the package beside others, from one below two folders without ``__init__.py``, where the
    short name ``grpc`` is the library, and from the one that has most of what is used."""
    settings, folder = LAYOUTS[layout]
    module = {"sdk": "tele/sdk/use.py", "out/grpc": "tele/out/proto/grpc/use.py", "api": "tele/use.py"}[user]
    files = {**_repository(settings, folder), f"{user}/{folder}/{module}": USER}
    graph = build_python_graph(tmp_path / "repo", files, dead_code=False)
    folders = [f"{project}/{folder}" for project in PARTS]
    dotted = module.removesuffix(".py").replace("/", ".")
    says = _python_says(tmp_path / "repo", folders, dotted, tmp_path / "outside")
    assert (
        _graph_says(graph, f"{user}/{folder}/{module}")
        == says
        == _python_says(tmp_path / "repo", folders[::-1], dotted, tmp_path / "again")
    )
    assert not list((tmp_path / "repo").rglob("ran"))


def test_a_part_that_is_not_in_the_repository_is_the_librarys(tmp_path: Path) -> None:
    files = {
        **_repository(*LAYOUTS["src"]),
        "sdk/src/tele/sdk/use.py": "from tele import cloud\nfrom tele.shim import bridge\nfrom grpc import channel\n",
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)
    imports = graph.get_edges(edge_type=EdgeType.IMPORTS, source_id="sdk/src/tele/sdk/use.py:use.py:File")
    assert {e.target_id for e in imports} == {"<external>:grpc:ExternalModule", "<external>:tele:ExternalModule"}


def test_an_update_gives_the_links_a_full_build_does(tmp_path: Path) -> None:
    user = "sdk/src/tele/sdk/use.py"

    def first(repo: Repo) -> None:
        for path, text in {**_repository(*LAYOUTS["src"]), user: USER}.items():
            if not path.startswith("api/src/tele/trace/"):
                repo.write(path, text)

    def move(repo: Repo) -> None:
        (repo.path / "api/src/tele/context.py").rename(repo.path / "sdk/src/tele/context.py")

    steps = run_replay(
        tmp_path,
        [
            ("one part is missing", first),
            ("it comes", lambda repo: repo.write("api/src/tele/trace/__init__.py", HERE.format("tracer"))),
            ("the package becomes a real one in another project", lambda repo: repo.write("out/common/src/tele/__init__.py", "")),
            ("and none again", lambda repo: (repo.path / "out/common/src/tele/__init__.py").unlink()),
            ("a module moves to another project", move),
        ],
    )
    for step in steps[1:]:
        assert _graph_says(step.incremental, user) == _graph_says(step.full, user), step.name
    missing, there, real, again, moved = (_graph_says(step.full, user) for step in steps)
    assert (missing["names"], there["names"]) == ("", "api/src/tele/trace/__init__.py")
    assert real["names"] == "" and real["below_a_gap"] == "out/common/src/tele/out/proto/common/__init__.py"
    assert again == there and moved == {**there, "second_name": "sdk/src/tele/context.py"}
