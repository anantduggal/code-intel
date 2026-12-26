"""Reads a graph by the version of code-intel that made it, for :mod:`side`::

    python -P eval/gate/ask.py GRAPH.db REPO OUT.json graph                 every symbol, and every link with its places
    python -P eval/gate/ask.py GRAPH.db REPO OUT.json names 6 ASKED.json    what is said of six symbols of each kind, by the
                                                                            commands ``impact`` and ``callers`` and by the tools of the MCP server
    python -P eval/gate/ask.py GRAPH.db REPO OUT.json these THESE.json      what is said to these questions: [["where", "price"], ..]

*ASKED.json*: the names that the other version was asked, which this one is asked as well."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import DEFINITION_KINDS, NodeKind
from code_intel.explorer.app import create_mcp_server
from code_intel.graph_diff import load_graph

#: They follow from all the other links and move with each of them
GROUPS = ("MEMBER_OF", "STEP_IN_PROCESS")
#: What an id of a symbol looks like, in a note of the graph
ID = re.compile(r"^([^\s:]+\.[a-z]+):([^\s:]+(?:::[^\s:]+)*):([A-Z][A-Za-z]+)$")
KINDS = {str(kind) for kind in NodeKind}


def _says(metadata: Any) -> str:
    return hashlib.sha256(json.dumps(metadata or {}, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _lines(metadata: Any) -> list[int]:
    said = metadata or {}
    places = [place[0] for place in said.get("places", ())] or list(said.get("lines", ()))
    one = said["call_at"][0] if said.get("call_at") else said.get("call_line")
    return sorted({*places, *([one] if one else [])})


def _less_sure(of_link: float, metadata: Any) -> dict[str, float]:
    """The lines of a link that are less sure than it: a link is as sure as its surest place."""
    sure = dict[str, float]()
    for line, *more in (metadata or {}).get("places", ()):
        sure[str(line)] = max(sure.get(str(line), 0.0), more[1] if len(more) > 1 else of_link)
    return {line: how for line, how in sure.items() if how < of_link}


def _texts(said: Any) -> Iterator[str]:
    if isinstance(said, str):
        yield said
    elif isinstance(said, dict):
        for each in said.values():
            yield from _texts(each)
    elif isinstance(said, list | tuple):
        for each in said:
            yield from _texts(each)


def graph(db: Path) -> dict[str, Any]:
    """With ``nowhere``: each note of a symbol or a link that has the form of an id and that no symbol has, whether the graph has its file or not: a note
    that kept the folder in which a file was built names a file that nobody has."""
    stored = load_graph(db.parent)
    ids = {node.id for node in stored.iter_nodes()}
    nowhere = set()
    for of, notes in (
        *((n.id, n.metadata) for n in stored.iter_nodes()),
        *((f"{e.source_id} => {e.target_id}", e.metadata) for e in stored.iter_edges()),
    ):
        for text in _texts(notes):
            if (said := ID.match(text)) is not None and said[3] in KINDS and text not in ids:
                nowhere.add(f"{of}\t{text}")
    links, less_sure = {}, {}
    for edge in stored.iter_edges():
        if str(edge.type) not in GROUPS:
            link = "\t".join((str(edge.type), edge.source_id, edge.target_id))
            links[link] = [edge.confidence, _lines(edge.metadata), _says(edge.metadata)]
            if lines := _less_sure(edge.confidence, edge.metadata):
                less_sure[link] = lines
    nodes = {
        node.id: [str(node.kind), node.start_line, node.end_line, _says(node.metadata), (node.metadata or {}).get("dead_status")]
        for node in stored.iter_nodes()
        if str(node.kind) not in ("Community", "Process")
    }
    return {"links": links, "less_sure": less_sure, "nodes": nodes, "nowhere": sorted(nowhere)}


def drawn(db: Path, many: int) -> list[str]:
    """Some symbols of each kind, by a hash of their ids; some with a mark in the name (``size#2``, ``err!``), which are asked without their number, too,
    as another symbol can have that name; and those whose name the most others have, which cost the most. Each by its id and by the name that a person
    types and our answers print."""
    of: dict[str, list[str]] = defaultdict(list)
    named: Counter[str] = Counter()
    said = {node.id: node for node in load_graph(db.parent).iter_nodes() if node.kind in DEFINITION_KINDS or str(node.kind) == "Field"}
    typed = {each: each.partition(":")[2].rpartition(":")[0] for each in said}
    for each in sorted(said, key=lambda each: hashlib.sha256(each.encode()).hexdigest()):
        named[said[each].name] += 1
        of[str(said[each].kind)].append(each)
        if re.search(r"[#!]", typed[each]):
            of["a mark in the name"].append(each)
    common = {name for name, _ in named.most_common(2)}
    of["a name of many"] = [next(each for each in sorted(said) if said[each].name == name) for name in sorted(common)]
    ids = [each for found in of.values() for each in found[:many]]
    names = [name for each in ids for name in (typed[each], said[each].qualified_name) if name]
    return list(dict.fromkeys([*ids, *names, *(re.sub(r"#\d+", "", name) for name in names)]))


TOOLS = ("callers", "impact", "context")
#: What follows from the tests or the definitions that stand beside it in the answer, and moves with each of them
FOLLOWS = {"tests-for": ("commands", "closest_commands", "notes", "error", "diff_ref"), "where": ("match", "total")}


def answer(db: Path, repo: Path, command: str, about: str) -> dict[str, Any]:
    """What a command says as JSON; ``none`` where it says that it has nothing, ``crash`` where it does not end."""
    all_of_them = [] if command == "tests-for" else ["--limit", "100000"]  # it lists each
    said = CliRunner().invoke(cli, [command, about, "--json", *all_of_them, "--repo", str(repo), "--db", str(db)])
    text = said.stdout  # Python warns of the code of a project on the other one
    if said.exit_code == 0 and "{" in text:
        return json.loads(text[text.index("{") :])
    if said.exception is None or isinstance(said.exception, SystemExit):  # it says so: no such symbol
        return {"none": said.output[-300:]}
    return {"crash": "".join(traceback.format_exception(said.exception))[-600:]}


def these(db: Path, repo: Path, asked: list[list[str]]) -> dict[str, Any]:
    out = {}
    for command, about in asked:
        said = answer(db, repo, command, about)
        out[f"{command} {about}"] = {word: each for word, each in said.items() if word not in FOLLOWS.get(command, ())}
    return out


def names(db: Path, repo: Path, many: int, asked: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    server = create_mcp_server(db, repo_path=repo)
    for_a_person = set(drawn(db, 1))
    began = time.process_time()

    def is_said(name: str, answer: dict[str, Any]) -> None:
        """With the seconds of the processor since the last one: who asks one question waits for that one."""
        nonlocal began
        now = time.process_time()
        out[name], began = {**answer, "cpu": round(now - began, 2)}, now

    for each in dict.fromkeys([*asked, *drawn(db, many)]):
        for tool in TOOLS:  # an agent asks these; they read the graph by another way than the commands
            try:
                said = asyncio.run(server.call_tool(tool, {"symbol": each}))
                is_said(f"mcp {tool} {each}", {"none" if getattr(said, "isError", False) else "text": str(said)})
            except Exception:  # noqa: BLE001 - whatever it is, it is the answer
                is_said(f"mcp {tool} {each}", {"crash": traceback.format_exc()[-600:]})
        for command in ("impact", "callers"):
            is_said(f"{command} {each}", answer(db, repo, command, each))
            if each in for_a_person:  # other code writes the text
                said = CliRunner().invoke(cli, [command, each, "--repo", str(repo), "--db", str(db)])
                if said.exception is not None and not isinstance(said.exception, SystemExit):
                    is_said(f"{command} {each}, for a person", {"crash": "".join(traceback.format_exception(said.exception))[-600:]})
                began = time.process_time()
    return out


if __name__ == "__main__":
    stored_at, checkout, into, what = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    if what == "graph":
        said_of_it = graph(stored_at)
    elif what == "these":
        said_of_it = these(stored_at, checkout, json.loads(Path(sys.argv[5]).read_text()))
    else:
        said_of_it = names(stored_at, checkout, int(sys.argv[5]), json.loads(Path(sys.argv[6]).read_text()))
    into.write_text(json.dumps(said_of_it))
