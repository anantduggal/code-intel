"""Who asks who uses a class, or a file, is told every line where a header names it and where it is imported."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import write_repo

LIB = "class Mail:\n    pass\n\n\nclass Box:\n    pass\n"
USE = """import os
from lib import (
    Box,
    Mail,
)


def send(
    first: Mail,
    rest: list[Mail],
) -> Mail:
    return first


def late():
    from lib import Mail
    return Mail
"""
WHOLE = "import lib\n\n\ndef post(m: lib.Mail):\n    return m\n"


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel" / "graph.db"


def _asked(repo: Repo, *args: str) -> str:
    given = [*args, "--db", str(_db(repo)), "--repo", str(repo.path)]
    return CliRunner().invoke(cli, given, catch_exceptions=False, env={"COLUMNS": "200"}).stdout


def _users(repo: Repo, name: str) -> dict[str, dict[str, Any]]:
    """What ``callers`` and ``impact`` say of each user's places."""
    callers, impact = (json.loads(_asked(repo, ask, name, "--json")) for ask in ("callers", "impact"))
    rows = {"callers": [*callers["callers"], *callers["references"]], "impact": [row for rows in impact["tiers"].values() for row in rows]}
    return {ask: {row["name"]: row.get("called_at") for row in found} for ask, found in rows.items()}


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "repo")
    for path, text in {"lib.py": LIB, "use.py": USE, "whole.py": WHOLE}.items():
        made.write(path, text)
    made.commit("mail")
    return made


def test_who_uses_a_python_class_is_named_with_every_line(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    places = {"send": [[9, 11], [10, 15], [11, 5]], "use.py": [[4, 4], [16, 20]], "late": [[17, 11]], "post": [[4, 16]]}
    # who is affected in use.py is `send`: that its file imports it, too, counts nobody twice
    assert _users(repo, "Mail") == {"callers": places, "impact": {user: at for user, at in places.items() if user != "use.py"}}
    listed = {line.split()[0]: line for line in _asked(repo, "callers", "Mail").splitlines() if ".py" in line}
    assert "9, 10, 11" in listed["send"] and "4, 16" in listed["use.py"]
    # of a file: who uses anything in it
    assert _users(repo, "lib.py")["callers"] == {**places, "use.py": [[3, 4], [4, 4], [16, 20]], "whole.py": [[1, 7]]}


def _places(tmp_path: Path, files: dict[str, str], kinds: set[EdgeType]) -> list[tuple[str, str, str]]:
    """(user, what it uses, the text from the link's place on) for each place of these links."""
    found = []
    for e in build_graph(write_repo(tmp_path / "repo", files), None).iter_edges():
        if e.type not in kinds or e.target_id.startswith("<external>"):
            continue
        path = e.source_id.split(":")[0].removeprefix("frontend/")
        for line, column, *_ in places_of(e.metadata) or [[0, 0]]:
            text = files[path].split("\n")[line - 1][column:] if line else "no place"
            found.append((e.source_id.split(":")[1], e.target_id.split(":")[1], text))
    return sorted(found)


@pytest.mark.parametrize(
    ("header", "places"),
    [
        ('x: "Mail"', ['Mail"): ...']),
        ('x: "Mail | None"', ['Mail | None"): ...']),
        ('x: "list[lib.Mail]"', ['Mail]"): ...']),
        ("x: Optional['Mail']", ["Mail']): ..."]),
        ("x: \"Optional['Mail']\"", ["Mail']\"): ..."]),
        ("x: Callable[[Mail, int], Mail]", ["Mail, int], Mail]): ...", "Mail]): ..."]),
        ("x: lib.Pair[int, Mail]", ["Mail]): ..."]),
        ("x: t.Optional[t.Sequence[Mail]]", ["Mail]]): ..."]),
        ("*all: Mail, é: str, last: Mail = None", ["Mail = None): ...", "Mail, é: str, last: Mail = None): ..."]),
        ('x: Annotated[Mail, "Mail"]', ['Mail, "Mail"]): ...']),  # what stands behind a type there is no type
        ('x: Literal["Mail"]', []),
        ('x: "no type at all, Mail"', []),
        ("x: '''\n  Mail |\n  dict[str, \"lib.Mail\"]'''", ["Mail |", "Mail\"]'''): ..."]),
        ('x: f"{Mail}"', []),
    ],
)
def test_a_type_in_a_header_has_its_place_however_it_is_written(tmp_path: Path, header: str, places: list[str]) -> None:
    use = f"import lib\nimport typing as t\nfrom lib import Mail\nfrom typing import Annotated, Callable, Literal, Optional\n\n\ndef send({header}): ...\n"
    found = _places(tmp_path, {"lib.py": LIB, "use.py": use}, {EdgeType.USES_TYPE})
    assert found == [("send", "Mail", place) for place in places]
    if "t." in header:  # a wrapper is no type
        assert len(build_graph(tmp_path / "repo", None).get_edges(EdgeType.USES_TYPE)) == 1


@pytest.mark.parametrize(
    ("files", "places"),
    [
        (
            {
                "lib.py": LIB,
                "pkg/__init__.py": "",
                "pkg/near.py": "from ..lib import Mail\n",
                "twice.py": "from lib import Mail, Mail\n",
                "a.py": "import lib, os\nimport lib as l\nfrom lib import Mail as M, \\\n    Box\nif os:\n    from lib import Box\n",
            },
            [
                ("a.py", "Box", "Box"),
                ("a.py", "Box", "Box"),
                ("a.py", "Mail", "Mail as M, \\"),
                ("a.py", "lib.py", "lib as l"),
                ("a.py", "lib.py", "lib, os"),
                ("near.py", "Mail", "Mail"),
                ("twice.py", "Mail", "Mail"),
                ("twice.py", "Mail", "Mail, Mail"),
            ],
        ),
        (
            {
                "package.json": '{"name": "x"}',
                "lib.ts": "export class Mail {}\nexport interface Post { a: 1 }\nexport default function make() {}\n",
                "a.ts": 'import make, {\n  Mail as M,\n  type Post,\n} from "./lib"\nimport "./lib"\nexport { Mail } from "./lib"\n'
                'const { Mail: N } = require("./lib")\n',
            },
            [
                ("a.ts", "Mail", 'Mail } from "./lib"'),
                ("a.ts", "Mail", 'Mail: N } = require("./lib")'),
                ("a.ts", "Mail", "Mail as M,"),
                ("a.ts", "Post", "Post,"),
                ("a.ts", "lib.ts", '"./lib"'),
                ("a.ts", "lib.ts", '"./lib"'),
                ("a.ts", "lib.ts", '"./lib"'),
                ("a.ts", "lib.ts", '"./lib")'),
                ("a.ts", "make", "make, {"),
            ],
        ),
        (
            {
                "go.mod": "module example.com/x\n\ngo 1.22\n",
                "lib/lib.go": "package lib\n\nfunc Send() {}\n",
                "use/use.go": 'package use\n\nimport (\n\t"fmt"\n\n\tl "example.com/x/lib"\n\t"example.com/x/lib"\n\t_ "example.com/x/lib"\n\t_ "example.com/x/lib"\n)\n\nfunc F() { l.Send(); lib.Send(); fmt.Println() }\n',
            },
            [("use.go", "lib.go", '"example.com/x/lib"')] * 4,  # Go allows the same import with _ more than once
        ),
    ],
    ids=["python", "typescript", "go"],
)  # fmt: skip
def test_each_import_has_its_place(tmp_path: Path, files: dict[str, str], places: list[tuple[str, str, str]]) -> None:
    assert _places(tmp_path, files, {EdgeType.IMPORTS, EdgeType.USES_TYPE}) == sorted(places)


def test_an_update_leaves_the_places_that_a_fresh_build_finds(repo: Repo, tmp_path: Path) -> None:
    kept = tmp_path / "kept" / "graph.db"  # outside, or the other build would read its files
    build(repo.path, kept, incremental=False)
    for step, (path, text) in enumerate({
        "use.py": "# one line more\n" + USE,
        "lib.py": "\n\n" + LIB,  # the files that import it are not read again
        "whole.py": WHOLE.replace("m: lib.Mail", "m: lib.Mail, n: 'lib.Mail'"),
    }.items()):  # fmt: skip
        repo.write(path, text)
        repo.commit(path)
        build(repo.path, kept, incremental=True)
        build(repo.path, tmp_path / str(step) / "graph.db", incremental=False)
        assert not stored_db_diff(resolve_graph(kept), resolve_graph(tmp_path / str(step) / "graph.db")), path


def test_a_line_more_above_an_import_leads_nowhere_else(tmp_path: Path) -> None:
    """An update reads the files again that depend on where a file's imports lead: a place says nothing about that."""

    def digest(name: str, text: str) -> dict[str, str]:
        graph: KnowledgeGraph = build_graph(write_repo(tmp_path / name, {"lib.py": LIB, "use.py": text}), None)
        return graph._import_digests["use.py"]

    assert digest("before", USE) == digest("after", "# one line more\n" + USE) != digest("other", USE.replace("    Box,\n", ""))
