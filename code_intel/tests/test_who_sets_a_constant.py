"""Who sets a constant of a Python module is told as who sets a field is: with the line and the value. Who reads one uses it."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph, dead_status

CONF = """import os

MODE = "on"
LIMIT = 3
if os.environ.get("FAST"):
    MODE = "fast"


def switch():
    global MODE
    MODE = "off"


def turn():
    global LIMIT
    LIMIT += 1


def show():
    return MODE


def own():
    MODE = "mine"
    return MODE


def given(MODE):
    return [LIMIT for LIMIT in MODE]


def gone():
    global LIMIT
    del LIMIT


def walrus():
    global MODE
    return (lambda: (MODE := "its own"))(), (MODE := "ours")
"""
APP = """import conf
from conf import LIMIT, MODE


def many():
    return conf.LIMIT + LIMIT


def ask():
    conf.MODE = "asked"
    conf.LIMIT, x = 1, 2
    for conf.LIMIT in range(3):
        print(x)


def typed():
    conf.MODE: str = "a"
    conf.LIMIT: int


MODE = "of the app"


def its():
    global MODE
    MODE = "its"
"""


def _links(graph, name: str) -> dict[str, dict[str, object]]:
    """Kind of link -> who has it to the constant -> the values that it sets, or the lines where it reads."""
    found: dict[str, dict[str, object]] = {"WRITES": {}, "REFERENCES": {}}
    for kind in (EdgeType.WRITES, EdgeType.REFERENCES):
        for e in graph.get_edges(edge_type=kind):
            if e.target_id == f"{name}:Constant":
                values = [tuple(value) for value in e.metadata.get("values", ())]
                found[kind.value][e.source_id.rsplit(":", 1)[0].replace("app.py:", "").replace("conf.py:", "")] = (
                    values if kind == EdgeType.WRITES else [line for line, *_ in places_of(e.metadata)]
                )
    return found


def test_who_sets_a_constant_and_who_reads_it(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"conf.py": CONF, "app.py": APP})
    assert _links(graph, "conf.py:MODE") == {
        "WRITES": {
            "conf.py": [(6, '"fast"')],
            "switch": [(11, '"off"')],
            "walrus": [(39, '"ours"')],
            "ask": [(10, '"asked"')],
            "typed": [(17, '"a"')],
        },
        "REFERENCES": {"show": [20]},
    }
    assert _links(graph, "conf.py:LIMIT") == {
        "WRITES": {"turn": [(16, "+= 1")], "gone": [(34, "del")], "ask": [(11, "1, 2"), (12, "range(3)")]},
        "REFERENCES": {"turn": [16], "many": [6, 6]},
    }
    assert _links(graph, "app.py:MODE") == {"WRITES": {"its": [(26, '"its"')]}, "REFERENCES": {}}


TABLES = """def table(): ...


def size(): ...


def other(): ...


LIMIT = 4
TABLE = {"a": table, "b": size}
SIZES: dict = {**TABLE, "c": LIMIT}
made = [other]
ONE = TWO = (size,)


def user(k):
    return TABLE[k]()
"""


def test_what_a_constant_holds_is_used_by_it(tmp_path: Path) -> None:
    """Who uses TABLE is reached from ``table``; the file that runs the line was the end of the way."""
    graph = build_graph(tmp_path, {"app.py": TABLES})
    users = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert users == {
        ("TABLE", "table"),
        ("TABLE", "size"),
        ("SIZES", "TABLE"),
        ("SIZES", "LIMIT"),
        ("app.py", "other"),
        ("ONE", "size"),
        ("TWO", "size"),
        ("user", "TABLE"),
    }


def test_what_stands_in_a_table_that_nobody_names_is_in_use(tmp_path: Path) -> None:
    """A framework may ask for the table by its name."""
    graph = build_graph(tmp_path, {"app.py": "def seen(): ...\n\n\nHOOKS = [seen]\n"})
    assert dead_status(graph, "app.py:seen:Function") == "alive"


def _write(files: dict[str, str]):
    def step(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return step


def test_an_update_gives_the_links_of_a_full_build(tmp_path: Path) -> None:
    steps = {
        "another value": _write({"conf.py": CONF.replace('MODE = "off"', 'MODE = "out"')}),
        "one that sets it goes": _write({"app.py": APP.replace('conf.MODE = "asked"', "pass")}),
        "the first line goes": _write({"conf.py": CONF.replace('MODE = "on"\n', "")}),
        "all of it comes back": _write({"conf.py": CONF, "app.py": APP}),
        "a table": _write({"table.py": TABLES}),
        "and what it holds goes": _write({"table.py": TABLES.replace("def size(): ...", "")}),
    }
    others = {f"other{i}.py": f"def other{i}(): ...\n" for i in range(20)}  # else one file is so much of it that all is built anew
    for step in run_replay(tmp_path, list(steps.items()), initial_files={"conf.py": CONF, "app.py": APP, **others}):
        assert step.incremental_path_taken, step.name
        assert not step.db_diff, step.name + chr(10) + step.db_diff[:900]
