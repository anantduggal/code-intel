"""What one version of code-intel does with one real project, for :mod:`judge` to hold beside what another version does::

    python -P eval/gate/side.py PROJECT TREE OUT.json.gz [--than BASE.json.gz --after TREE] [--only SLOW.json]

PROJECT is a name in ``projects.json``, or one kind of what is made there, ``hard-rust: many options``, TREE a checkout of code-intel with its ``.venv``. Written down are how each command ended, its seconds and
memory, every link with its places, an update beside a whole build, and the answers of ``diff-impact``, ``pr``, ``impact`` and ``callers``. *--than*: the
other side, whose seconds give each command its limit, and whose names are asked, too. *--after*: the version that people have now, whose graph this one
updates, as it does on the first day of a release. *--only*: a second run, of the steps that :mod:`judge` wrote down there and of the builds that they
stand on. The project is read and never run. No model is asked: no command of the list asks one, and no
key or login is handed on."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import judge  # noqa: E402 - they stand beside this file, which is no package
import made  # noqa: E402

#: A command that takes ten times as long as on the other side does not end, for who waits for it; short ones have a minute
LIMIT, LEAST, TIMES = 1500, 60, 10
#: What is made is small: each step of it has an end of its own, and the next one runs
OF_WHAT_IS_MADE = 120
#: The update that only the new side makes
OVER = "over the graph of the present version"
#: What one ordinary commit costs who has the graph of the commit before it: an update, a review, a ``pr``
ONE = judge.ONE
#: What both versions are asked about the symbols whose links differ between their graphs; the new side alone knows them, and asks both
MOVED, SYMBOLS = "where the links moved", 20
#: Nodes that nobody asks about, or that the graph has no record of
NOT_ASKED = ("", "Folder", "ExternalModule")
#: Its mode where the present version makes no graph that could be updated
NONE = "the present version makes no graph"
#: An update that crashes is caught, and a whole build made in its place, which ends well
HIDDEN = "Incremental build failed"
#: What a command says of an error on the way, though it ends well
COMPLAINT = re.compile(r"^.*(?:Traceback|Error\b|[Ff]ailed|could not).*$", re.MULTILINE)
ENDINGS = {
    "python": ["*.py"],
    "typescript": ["*.ts", "*.tsx", "*.js", "*.jsx", "*.vue"],
    "go": ["*.go"],
    "rust": ["*.rs"],
}


def _word(name: str) -> str:
    return re.sub(r"\W+", "-", name)


def _in_turn(lists: Iterable[Iterable[str]]) -> list[str]:
    """The first of each, then the second of each; every one once."""
    return list(dict.fromkeys(each for row in zip_longest(*lists) for each in row if each is not None))


def moved(was: dict[str, Any], now: dict[str, Any], many: int = SYMBOLS) -> list[str]:
    """Symbols at the ends of the links that differ between two graphs: of those that are gone, less sure, new and otherwise another in turn, and of each
    such lot the kinds of link and of symbol in turn, the most frequent first. Of all symbols a change touches a handful, and a draw from all of them
    met none: ``tests-for`` lost the tests of each function that a class holds in a field, and nobody was asked about one."""
    found: dict[str, dict[tuple[str, str, str], set[str]]] = {how: defaultdict(set) for how in ("gone", "less sure", "new", "another")}
    a, b, nodes = was["links"], now["links"], was["nodes"] | now["nodes"]
    for link in a.keys() | b.keys():
        before, after = ((side["links"].get(link), side.get("less_sure", {}).get(link)) for side in (was, now))
        if before == after:
            continue
        how = "gone" if link not in b else "new" if link not in a else "less sure" if b[link][0] < a[link][0] else "another"
        kind, user, target = link.split("\t")
        for end, symbol in (("user", user), ("target", target)):
            if (what := nodes.get(symbol, ("",))[0]) not in NOT_ASKED:
                found[how][kind, end, what].add(symbol)
    lots = []
    for of in found.values():
        kinds = sorted(of.items(), key=lambda each: (-len(each[1]), each[0]))
        lots.append(_in_turn(sorted(ids, key=lambda each: hashlib.sha256(each.encode()).hexdigest()) for _, ids in kinds))
    return _in_turn(lots)[:many]


def questions(symbols: list[str], nodes: dict[str, Any]) -> list[list[str]]:
    """What is asked about each: who uses it, its tests, and where something of its name is, and of the beginning of its name. A part of a name is looked
    for only where nothing has it as a whole: with one new constant ``AlertDialog`` nobody was led to ``AlertDialogContent`` any more."""
    out = []
    for each in symbols:
        out += [[command, each] for command in ("impact", "callers", "tests-for")]
        kind = nodes[each][0]
        if kind == "File" or not each.endswith(
            f":{kind}"
        ):  # neither a file nor an address, by which an endpoint ends, is a name to look for
            continue
        name = judge.name_of(each)
        begins = re.sub(r"(?:_+[^_]+|(?<=[a-z0-9])[A-Z]+[^A-Z_]*)$", "", name)
        out += [["where", word] for word in (name, begins) if len(word) > 2]
    return [list(each) for each in dict.fromkeys(map(tuple, out))]


class Side:
    def __init__(
        self, project: dict[str, Any], tree: Path, than: dict[str, Any], after: Path | None, work: Path, only: set[str] | None = None
    ) -> None:
        self.project, self.tree, self.after, self.work, self.only = project, tree, after, work, only
        self.repo = work / "repo"
        self.than = than.get("ran", {})
        self.updated = than.get("updates", {})
        self.present = than.get("graph")
        whole = than.get("answers", {}).get("the whole project") or {}
        self.asked = list(
            dict.fromkeys(name.partition(" ")[2] for name in whole if name.startswith("impact ") and not name.endswith(", for a person"))
        )
        self.ran: dict[str, dict[str, Any]] = {}
        self.one_at_a_time = threading.Lock()  # git, where it makes another checkout
        (work / "home").mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(work / "home"),
            "TMPDIR": str(work),
            "LANG": "en_US.UTF-8",
            "CODE_INTEL_EMBED_MODEL": "off",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def wants(self, *steps: str) -> bool:
        return self.only is None or not self.only.isdisjoint(steps)

    def wants_some_of(self, name: str) -> bool:
        return self.only is None or any(step.startswith(f"{name}: ") for step in self.only)

    def git(self, *args: str, at: Path | None = None) -> str:
        command = ["git", "-C", str(at or self.repo), "-c", "core.hooksPath=/dev/null", *args]
        said = subprocess.run(command, capture_output=True, text=True, env=self.env)
        if said.returncode:
            raise RuntimeError(f"git {args[0]}: {said.stderr[-300:]}")
        return said.stdout

    def fetch(self) -> None:
        """The pinned commit with a short history, and each commit that is named, with its parent; or several projects beside each other."""
        self.repo.mkdir()
        if repos := self.project.get("repos"):
            said = []
            for each in repos:
                at = self.work / each["name"]
                at.mkdir()
                for args in (
                    ["init", "-q"],
                    ["fetch", "-q", "--no-tags", "--depth=1", each["url"], each["sha"]],
                    ["checkout", "-q", each["sha"]],
                ):
                    self.git(*args, at=at)
                said.append(f'[[repos]]\nname = "{each["name"]}"\npath = "../{each["name"]}"\n')
            (self.repo / ".code-intel.toml").write_text("\n".join(said))
            return
        self.git("init", "-q")
        # The named ones first: a fetch with a depth ends the history at that place, also one that is there already.
        for named in self.project.get("commits", ()):
            self.git("fetch", "-q", "--no-tags", "--depth=2", self.project["url"], named["sha"])
        self.git("fetch", "-q", "--no-tags", f"--depth={self.project.get('history', 60)}", self.project["url"], self.project["sha"])
        self.git("checkout", "-q", "--detach", self.project["sha"])
        if self.project.get("made"):
            self.make()

    def make(self) -> None:
        """Two commits on top, see :mod:`made`: what is pinned is the last one then, and both are asked about."""
        when = dict.fromkeys(("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"), "2026-01-01T00:00:00Z")
        who = {f"GIT_{word}_{what}": "gate" for word in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
        self.env |= when | who
        for name in made.commits(self.repo, self.project["language"], self.project["kind"]):
            self.git("add", "-f", "made")
            self.git("commit", "-q", "--no-verify", "-m", name)
            sha = self.git("rev-parse", "HEAD").strip()
            self.project.setdefault("commits", []).insert(0, {"sha": sha, "why": name})
            self.project["sha"] = sha
        self.asked = [*made.ASKED, *(each for each in self.asked if each not in made.ASKED)]

    def checkout(self, name: str, commit: str) -> Path:
        at = self.work / f"at-{_word(name)}"
        with self.one_at_a_time:
            self.git("worktree", "add", "-q", "--detach", str(at), commit)
        return at

    def run(self, name: str, *args: str, tree: Path | None = None) -> str | None:
        """What a command printed; None where it did not end as it should. How it ended is written down under *name* either way."""
        tree = tree or self.tree
        python = tree / ".venv/bin/python"
        other = self.than.get(name, {})
        limit = max(LEAST, TIMES * other["wall"]) if "wall" in other else LIMIT
        if self.project.get("made"):
            limit = min(limit, OF_WHAT_IS_MADE)
        self.say(f"begins    {name}")
        out, err, took = (self.work / f"{_word(name)}.{end}" for end in ("out", "err", "took"))
        began = time.monotonic()
        with out.open("wb") as o, err.open("wb") as e:
            running = subprocess.Popen(
                [sys.executable, "-I", str(HERE / "start.py"), str(took), str(python if python.exists() else sys.executable), "-P", *args],
                cwd=self.work,
                env=self.env | {"PYTHONPATH": str(tree)},
                stdin=subprocess.DEVNULL,
                stdout=o,
                stderr=e,
                start_new_session=True,
            )
            try:
                running.wait(limit)
            except subprocess.TimeoutExpired:
                os.killpg(running.pid, signal.SIGKILL)
                running.wait()
        used = json.loads(took.read_text()) if took.exists() else {"code": None, "cpu": 0.0, "maxrss": 0}  # it had no end
        code = used["code"]
        text, printed = err.read_text(errors="replace"), out.read_text(errors="replace")
        end = "no end" if code is None else "ok" if code == 0 and HIDDEN not in text + printed else "crash"
        said = {"end": end, "wall": round(time.monotonic() - began, 2), "cpu": round(used["cpu"], 2)}
        said["mib"] = round(used["maxrss"] / (2**20 if sys.platform == "darwin" else 2**10))
        if end != "ok":
            said["why"] = text[-1500:]
        elif found := COMPLAINT.findall(text):
            said["complaints"] = sorted({re.sub(r"\d+|/\S+", "..", each)[:200] for each in found})
        self.ran[name] = said
        if tree != self.tree:
            said["by"] = judge.PRESENT
        end = f"no end in {limit:.0f} s" if code is None else end
        self.say(f"{end:9} {name}: {said['wall']} s of the clock, {said['cpu']} of the processor, {said['mib']} MiB")
        return printed if end == "ok" else None

    def say(self, line: str) -> None:
        """At once: who waits for a run has to see where it stands."""
        print(f"{time.strftime('%H:%M:%S')} {self.project['name']}: {line}", flush=True)

    def cli(self, name: str, repo: Path, *args: str, tree: Path | None = None) -> str | None:
        return self.run(name, "-m", "code_intel.cli", *args, "--repo", str(repo), tree=tree)

    def json(self, name: str, repo: Path, *args: str) -> Any | None:
        said = self.cli(name, repo, *args)
        return None if said is None else json.loads(said[said.index("{") :])

    def graph(self, into: str) -> str:
        return str(self.work / f"graph-{_word(into)}" / "graph.db")

    def build(self, name: str, repo: Path, into: str, *more: str, tree: Path | None = None) -> str | None:
        """How the build says it went, ``full`` or ``incremental``."""
        said = self.cli(name, repo, "build", "--json", "--db", self.graph(into), *more, tree=tree)
        return None if said is None else json.loads(said[said.index("{") :])["mode"]

    def read(self, name: str, repo: Path, graph: str, *more: str, tree: Path | None = None) -> Any | None:
        """What :mod:`ask` reads out of a graph, by the version that made it."""
        out = self.work / f"{_word(name)}.json"
        said = self.run(name, str(HERE / "ask.py"), self.graph(graph), str(repo), str(out), *more, tree=tree)
        return json.loads(out.read_text()) if said is not None else None

    def whole(self, out: dict[str, Any]) -> None:
        """What is asked of the graph of the pinned commit."""
        if out["graph"] is None and self.only is None:
            return
        (self.work / "names").write_text(json.dumps(self.asked))
        many = str(self.project.get("names", 6))
        if self.wants(judge.QUESTIONS):
            out["answers"]["the whole project"] = self.read(judge.QUESTIONS, self.repo, "whole", "names", many, str(self.work / "names"))
        if self.wants("dead", "dead, for a person"):
            out["answers"]["dead"] = self.json("dead", self.repo, "dead", "--json", "--limit", "100000", "--db", self.graph("whole"))
        if self.wants("dead, for a person"):
            self.cli("dead, for a person", self.repo, "dead", "--db", self.graph("whole"))
        if self.only is not None:
            return
        places = {
            f"{link.split(chr(9))[1].partition(':')[0]}:{line}"
            for link, (_, lines, _) in (out["graph"] or {"links": {}})["links"].items()
            for line in lines
        }
        for said in [*(out["answers"]["the whole project"] or {}).values(), out["answers"]["dead"] or {}]:
            places |= {what for _, what in judge.Told(said).named}
        out["texts"].update(self.texts(self.repo, places))

    def where_it_moved(self, out: dict[str, Any]) -> None:
        """The graph of the pinned commit that the present version makes, once more, and the same questions to both. Nothing moved, nothing to ask."""
        if self.after is None or self.present is None or not (symbols := moved(self.present, out["graph"])):
            return
        build, ask = (
            f"{MOVED}: the present version",
            f"{MOVED}: the present version is asked",
        )  # neither is a build of this side, see spread.py
        said = None
        if self.build(build, self.repo, MOVED, tree=self.after) is not None:
            (these := self.work / "questions").write_text(json.dumps(questions(symbols, self.present["nodes"] | out["graph"]["nodes"])))
            said = self.read(ask, self.repo, MOVED, "these", str(these), tree=self.after)
        if said is None:  # that is told on its own side, or it is a question that the present version cannot be asked
            for name in (build, ask):
                if self.ran.get(name, {}).get("end", "ok") != "ok":
                    self.say(f"not asked   {MOVED}: {self.ran.pop(name)['why'][-300:]}")
            return
        now = self.read(f"{MOVED}: asked", self.repo, "whole", "these", str(these))
        if now is None:  # how it ended is told, once
            return
        out["moved"] = {"base": said, "new": now}
        places = {what for answers in (said, now) for answer in answers.values() for _, what in judge.Told(answer).named}
        out["texts"].update(self.texts(self.repo, places))

    def texts(self, repo: Path, places: set[str]) -> dict[str, str]:
        """What stands in each line that is named, for whoever reads what is gone."""
        of: dict[str, list[str]] = {}
        out = {}
        for place in places:
            file, _, line = place.rpartition(":")
            if not line.isdigit():
                continue
            if file not in of:
                of[file] = (repo / file).read_text(errors="replace").split("\n") if (repo / file).is_file() else []
            if 0 < int(line) <= len(of[file]):
                out[place] = of[file][int(line) - 1].strip()[: judge.A_TEXT]
        return out

    def update(
        self, name: str, old: str, whole: dict[str, Any] | None, tree: Path | None = None, *, to: str | None = None, is_tried: bool = False
    ) -> dict[str, Any]:
        """An update from a commit to the pinned one, or to that one, beside the *whole* build of it: what differs. The graph that is updated is of
        this version, and with *tree* of that one. *is_tried*: where it is no update but a build, that is all."""
        repo = self.checkout(name, old)
        if self.build(f"{name}: before", repo, name, tree=tree) is None and tree is not None:
            del self.ran[f"{name}: before"]  # the other version could not build it, and that is told on its own side
            return {"mode": NONE}
        if not self.wants(f"{name}: update", f"{name}: read"):
            return {}
        self.git("checkout", "-q", "-f", "--detach", to or self.project["sha"], at=repo)
        mode = self.build(f"{name}: update", repo, name, "--incremental")
        if (mode == "full" and is_tried) or not self.wants(f"{name}: read"):
            return {"mode": mode}
        updated = self.read(f"{name}: read", repo, name, "graph")
        if updated is None or whole is None:
            return {"mode": mode}
        a, b = whole["links"], updated["links"]
        nodes, now = whole["nodes"], updated["nodes"]
        return {
            "mode": mode,
            "gone": sorted(a.keys() - b.keys()),
            "new": sorted(b.keys() - a.keys()),
            "says something else": sorted(link for link in a.keys() & b.keys() if a[link] != b[link]),
            "symbols": sorted(each for each in nodes.keys() | now.keys() if nodes.get(each) != now.get(each)),
        }

    def updates(self, out: dict[str, Any]) -> None:
        """The update to the pinned commit over as many commits as this version updates and does not build anew, or over as many as the other side did."""
        back = self.git("rev-list", "--first-parent", "-n21", self.project["sha"]).split()
        spans = [int(name.split()[2]) for name in self.updated if name.startswith("the last ")] or [
            n for n in (20, 10, 5, 2, 1) if n < len(back)
        ]
        if self.project.get("made"):  # the last commit alone: what arrives has to be seen by an update
            spans = [1]
        if not self.wants_some_of(f"the last {spans[-1]} commits"):  # a second run has the one span of the first
            return
        for many in spans:
            why = f"the last {many} commits"
            said = self.update(why, back[many], out["graph"], is_tried=many != spans[-1])
            if many == spans[-1] or said["mode"] in (None, "incremental"):
                break
            for name in [name for name in list(self.ran) if name.startswith(why)]:
                del self.ran[name]  # in place: the other steps write there, too
        out["updates"][why] = said
        if self.after is not None and self.wants_some_of(OVER):  # its graph and this version: only the new side has it
            out["updates"][OVER] = self.update(OVER, back[many], out["graph"], self.after)

    @staticmethod
    def of_its_graph(name: str) -> list[str]:
        """What is asked about a commit of the graph that lies there, in this order: a ``pr`` keeps graphs that the next one finds. The review is not: it
        builds both sides itself, and keeps and finds nothing."""
        return [f"{name}: {command}{whom}" for command in ("diff-impact", "pr") for whom in ("", ", for a person")]

    def commit(self, out: dict[str, Any], nth: int, commit: str, why: str) -> None:
        name = f"{commit[:12]}, {why}"
        if not self.wants_some_of(name):
            return
        repo, graph = self.repo, "whole"  # it is there for the pinned one
        if commit != self.project["sha"]:
            repo, graph = self.checkout(name, commit), name
            if self.wants(f"{name}: build", *self.of_its_graph(name)) and self.build(f"{name}: build", repo, name) is None:
                return
        spec, db = f"{commit}^..{commit}", ["--db", self.graph(graph)]
        asked = [("diff-impact", [spec, *db], ["--json"]), ("pr", ["--base", f"{commit}^", "--head", commit, *db], ["--json"])]
        if nth == 0:  # it builds both sides of the commit itself, and asks no model
            asked.append(("review", [spec, "--no-model", "--no-cache", "--no-description"], ["--format", "json"]))
        if nth == 0 and self.project.get("made"):  # a real one is asked where the graph of the commit before is there
            asked.append((judge.HANDED, [spec, "--no-cache"], ["--format", "json"]))
        in_turn = self.of_its_graph(name)

        def is_wanted(step: str) -> bool:
            """Itself, or one after it, which would begin with less than it did in the first run."""
            return self.wants(step, *(in_turn[in_turn.index(step) :] if step in in_turn else ()))

        for command, args, as_json in asked:
            if is_wanted(f"{name}: {command}"):
                self.said(out, f"{name}: {command}", repo, commit, command, *args, *as_json)
            if nth == 0 and command != judge.HANDED and is_wanted(f"{name}: {command}, for a person"):  # other code writes the text
                self.cli(f"{name}: {command}, for a person", repo, command, *args)

    def said(self, out: dict[str, Any], name: str, repo: Path, commit: str, *args: str) -> None:
        """What a command answers about a commit, and the lines that it names."""
        answer = out["answers"][name] = self.json(name, repo, *args)
        checks = (answer or {}).get("checks")
        # A ``pr`` ends well where its checks do not, and says so in its answer
        if isinstance(checks, dict) and (why := checks.pop("error", None)):
            self.ran[name] |= {"end": judge.NO_CHECKS, "why": why}
        named = {what for _, what in judge.Told(answer or {}).named}
        out["texts"].update({f"{commit[:12]}:{place}": text for place, text in self.texts(repo, named).items()})

    def one_update(self, out: dict[str, Any], commit: str) -> None:
        """One commit for who has built the one before it, beside a whole build of that commit."""
        whole = out["graph"]
        if commit != self.project["sha"] and self.wants_some_of(f"{ONE}, whole"):
            name = f"{ONE}, whole"
            repo = self.checkout(name, commit)
            whole = None if self.build(f"{name}: build", repo, name) is None else self.read(f"{name}: read", repo, name, "graph")
        if self.wants_some_of(ONE) and (whole is not None or self.only is not None):
            out["updates"][ONE] = self.update(ONE, f"{commit}^", whole, to=commit)

    def one_review(self, out: dict[str, Any], commit: str) -> None:
        """A review, what it hands to a model, and a ``pr`` for who has built the commit before, where a build puts it. They keep their own graphs
        beside it, so each begins with what lay there before, in a checkout that nothing else works in."""
        name = f"{commit[:12]}, {ONE}"  # as every answer about a commit: what it says for certain is held against merged code
        if not self.wants_some_of(name):
            return
        repo = self.checkout(name, f"{commit}^")
        state, kept = repo / ".code-intel", self.work / "kept-state"
        db = ("--db", str(state / "graph.db"))  # said, for a command looks for it below the folder that it is started in
        if self.cli(f"{name}: build", repo, "build", *db) is None:
            return
        self.git("checkout", "-q", "-f", "--detach", commit, at=repo)
        shutil.copytree(state, kept, symlinks=True)
        for command, args in (
            ("review", [f"{commit}^..{commit}", "--no-model", "--no-description", "--format", "json"]),
            (judge.HANDED, [f"{commit}^..{commit}"]),  # as much as a model gets, and it asks none
            ("pr", ["--base", f"{commit}^", "--head", commit, *db, "--json"]),
        ):
            if not self.wants(f"{name}: {command}"):
                continue
            shutil.rmtree(state)
            shutil.copytree(kept, state, symlinks=True)
            self.said(out, f"{name}: {command}", repo, commit, command, *args)

    def commits(self) -> list[tuple[str, str]]:
        """The commits that are asked about, each with its name: those that are named, and the last ordinary ones before the pinned one."""
        out = [(named["sha"], named["why"]) for named in self.project.get("commits", ())]
        ends = ENDINGS[self.project["language"]]
        many = f"-n{self.project.get('last', 4)}"
        last = self.git("log", "--no-merges", "--format=%H %P", many, self.project["sha"], "--", *ends).splitlines()
        return out + [(line.split()[0], "one of the last") for line in last if len(line.split()) > 1]

    def all(self) -> dict[str, Any]:
        self.say("begins    to lay it out")
        self.fetch()
        out: dict[str, Any] = {"project": self.project["name"], "graph": None, "updates": {}, "answers": {}, "texts": {}}
        commits = self.commits() if "repos" not in self.project else []
        on_it = [step for commit, why in commits if commit == self.project["sha"] for step in self.of_its_graph(f"{commit[:12]}, {why}")]
        if (
            self.wants("build", "read", judge.QUESTIONS, "dead", "dead, for a person", *on_it)
            and self.build("build", self.repo, "whole") is not None
            and self.wants("read")
        ):
            out["graph"] = self.read("read", self.repo, "whole", "graph")
        with ThreadPoolExecutor(int(os.environ.get("GATE_AT_ONCE", "3"))) as pool:
            if out["graph"] is None and self.only is None:  # nothing to hold an update beside; the other commits are told by themselves
                commits = [each for each in commits if each[0] != self.project["sha"]]
            # the longest first, each in a lane of its own: one after the other they are longer than a job may be
            steps = [pool.submit(self.commit, out, 0, *each) for each in commits[:1]]
            if "repos" not in self.project and (out["graph"] is not None or self.only is not None):
                steps.append(pool.submit(self.updates, out))
            if not self.project.get("made"):
                steps += [pool.submit(small, out, commit) for commit, _ in commits[:1] for small in (self.one_update, self.one_review)]
            steps.append(pool.submit(self.whole, out))
            if out["graph"] is not None:
                steps.append(pool.submit(self.where_it_moved, out))
            steps += [pool.submit(self.commit, out, nth, *each) for nth, each in enumerate(commits[1:], 1)]
            for step in steps:
                step.result()
        return out | {"ran": dict(sorted(self.ran.items()))}


def main() -> None:
    asked = argparse.ArgumentParser()
    asked.add_argument("project")
    asked.add_argument("tree", type=Path)
    asked.add_argument("out", type=Path)
    asked.add_argument("--than", type=Path)
    asked.add_argument("--after", type=Path)
    asked.add_argument("--only", type=Path)
    args = asked.parse_args()
    known = {each["name"]: each for each in json.loads((HERE / "projects.json").read_text())}
    than = {part["project"]: part for part in judge.parts(args.than)} if args.than else {}
    name, _, only = args.project.partition(": ")
    project = known[name]
    if project.get("made"):
        kinds = [only] if only else made.kinds(project["language"])
        asked_for = [{**project, "name": f"{name}: {kind}", "kind": kind} for kind in kinds]
    else:
        asked_for = [project]
    only = json.loads(args.only.read_text()) if args.only else {}
    out = []
    for each in [each for each in asked_for if not args.only or each["name"] in only]:
        with tempfile.TemporaryDirectory(prefix="gate-", ignore_cleanup_errors=True) as work:
            steps = set(only[each["name"]]) if args.only else None
            side = Side(
                each, args.tree.resolve(), than.get(each["name"], {}), args.after and args.after.resolve(), Path(work).resolve(), steps
            )
            out.append(side.all())
    args.out.write_bytes(gzip.compress(json.dumps(out).encode(), mtime=0))


if __name__ == "__main__":
    main()
