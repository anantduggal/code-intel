"""What one version of code-intel does with one real project, for :mod:`judge` to hold beside what another version does::

    python -P eval/gate/side.py PROJECT TREE OUT.json.gz [--than BASE.json.gz]

PROJECT is a name in ``projects.json``, TREE a checkout of code-intel with its ``.venv``. Written down are how each command ended, its seconds and
memory, every link with its places, an update beside a whole build, and the answers of ``diff-impact``, ``pr``, ``impact`` and ``callers``. *--than*: the
other side, whose seconds give each command its limit. The project is read and never run. No model is asked: no command of the list asks one, and no
key or login is handed on."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
#: A command that takes ten times as long as on the other side does not end, for who waits for it; short ones have a minute
LIMIT, LEAST, TIMES = 1500, 60, 10
#: What a command says of an error on the way, though it ends well
COMPLAINT = re.compile(r"^.*(?:Traceback|Error\b|[Ff]ailed|could not).*$", re.MULTILINE)
ENDINGS = {
    "python": ["*.py"],
    "typescript": ["*.ts", "*.tsx", "*.js", "*.jsx", "*.vue"],
    "go": ["*.go"],
    "rust": ["*.rs"],
}


class Side:
    def __init__(self, project: dict[str, Any], tree: Path, than: dict[str, Any], work: Path) -> None:
        self.project, self.tree, self.work = project, tree, work
        self.repo = work / "repo"
        self.than = than.get("ran", {})
        whole = than.get("answers", {}).get("the whole project") or {}
        self.asked = list(dict.fromkeys(name.partition(" ")[2] for name in whole))
        self.ran: dict[str, dict[str, Any]] = {}
        python = tree / ".venv/bin/python"
        self.python = str(python if python.exists() else sys.executable)
        (work / "home").mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(work / "home"),
            "TMPDIR": str(work),
            "LANG": "en_US.UTF-8",
            "PYTHONPATH": str(tree),
            "CODE_INTEL_EMBED_MODEL": "off",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def git(self, *args: str) -> str:
        said = subprocess.run(
            ["git", "-C", str(self.repo), "-c", "core.hooksPath=/dev/null", *args], capture_output=True, text=True, env=self.env
        )
        if said.returncode:
            raise RuntimeError(f"git {args[0]}: {said.stderr[-300:]}")
        return said.stdout

    def fetch(self) -> None:
        """The pinned commit with a short history, and each commit that is named, with its parent."""
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("fetch", "-q", "--no-tags", f"--depth={self.project.get('history', 60)}", self.project["url"], self.project["sha"])
        for named in self.project.get("commits", ()):
            self.git("fetch", "-q", "--no-tags", "--depth=2", self.project["url"], named["sha"])

    def lay_out(self, commit: str) -> None:
        self.git("checkout", "-q", "-f", "--detach", commit)
        self.git("clean", "-ffdxq")

    def run(self, name: str, *args: str) -> str | None:
        """What a command printed; None where it did not end as it should. How it ended is written down under *name* either way."""
        other = self.than.get(name, {})
        limit = max(LEAST, TIMES * other["wall"]) if "wall" in other else LIMIT
        out, err = self.work / "out", self.work / "err"
        began = time.monotonic()
        with out.open("wb") as o, err.open("wb") as e:
            running = subprocess.Popen(
                [self.python, "-P", *args],
                cwd=self.work,
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=o,
                stderr=e,
                start_new_session=True,
            )
            while True:
                pid, status, used = os.wait4(running.pid, os.WNOHANG)
                if pid:
                    break
                if time.monotonic() - began > limit:
                    os.killpg(running.pid, signal.SIGKILL)
                    _, status, used = os.wait4(running.pid, 0)
                    status = None
                    break
                time.sleep(0.02)
        running.returncode = 0  # waited for above
        code = None if status is None else os.waitstatus_to_exitcode(status)
        text = err.read_text(errors="replace")
        # ``pr --fail-on`` and the like end with 1 on purpose; whoever dies of an error says so on the way
        end = "no end" if code is None else "ok" if code == 0 else "crash"
        said = {"end": end, "wall": round(time.monotonic() - began, 2), "cpu": round(used.ru_utime + used.ru_stime, 2)}
        said["mib"] = round(used.ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10))
        if end != "ok":
            said["why"] = text[-1500:]
        elif found := COMPLAINT.findall(text):
            said["complaints"] = sorted({re.sub(r"\d+|/\S+", "..", each)[:200] for each in found})
        self.ran[name] = said
        return out.read_text(errors="replace") if end == "ok" else None

    def cli(self, name: str, *args: str) -> str | None:
        return self.run(name, "-m", "code_intel.cli", *args, "--repo", str(self.repo))

    def build(self, name: str, into: str, *more: str) -> str | None:
        """How the build says it went, ``full`` or ``incremental``."""
        said = self.cli(name, "build", "--json", "--db", str(self.work / into / "graph.db"), *more)
        return None if said is None else json.loads(said[said.index("{") :])["mode"]

    def read(self, name: str, graph: str, *more: str) -> Any | None:
        """What :mod:`ask` reads out of a graph, by the version that made it."""
        out = self.work / "asked.json"
        out.unlink(missing_ok=True)
        said = self.run(name, str(HERE / "ask.py"), str(self.work / graph / "graph.db"), str(self.repo), str(out), *more)
        return json.loads(out.read_text()) if said is not None else None

    def update(self, name: str, old: str, new: str) -> dict[str, Any]:
        """An update from one commit to the other beside a whole build of the later one: what differs, by this version alone."""
        self.lay_out(old)
        self.build(f"{name}: before", name)
        self.lay_out(new)
        mode = self.build(f"{name}: update", name, "--incremental")
        self.build(f"{name}: whole", f"{name}-whole")
        updated, whole = self.read(f"{name}: read", name, "graph"), self.read(f"{name}: read whole", f"{name}-whole", "graph")
        if updated is None or whole is None:
            return {"mode": mode}
        links = {
            word: sorted(a.keys() - b.keys())
            for word, a, b in (("gone", whole["links"], updated["links"]), ("new", updated["links"], whole["links"]))
        }
        other = sorted(k for k in whole["links"].keys() & updated["links"].keys() if whole["links"][k] != updated["links"][k])
        nodes = sorted(k for k in whole["nodes"].keys() | updated["nodes"].keys() if whole["nodes"].get(k) != updated["nodes"].get(k))
        return {"mode": mode, **links, "says something else": other, "symbols": nodes}

    def commits(self) -> list[tuple[str, str]]:
        """The commits that are asked about, each with its name: those that are named, and the last ordinary ones before the pinned one."""
        out = [(named["sha"], named["why"]) for named in self.project.get("commits", ())]
        ends = ENDINGS[self.project["language"]]
        last = self.git(
            "log", "--no-merges", "--format=%H %P", f"-n{self.project.get('last', 4)}", self.project["sha"], "--", *ends
        ).splitlines()
        return out + [(line.split()[0], "one of the last") for line in last if len(line.split()) > 1]

    def all(self) -> dict[str, Any]:
        self.fetch()
        sha = self.project["sha"]
        self.lay_out(sha)
        out: dict[str, Any] = {"project": self.project["name"], "ran": self.ran, "updates": {}, "answers": {}}
        mode = self.build("build", "whole")
        out["graph"] = self.read("read", "whole", "graph") if mode else None
        (self.work / "names.json").write_text(json.dumps(self.asked))
        many = str(self.project.get("names", 6))
        asked = self.read("impact and callers", "whole", "names", many, str(self.work / "names.json")) if mode else None
        out["answers"]["the whole project"] = asked
        for new, old, why in self.steps():
            out["updates"][why] = self.update(why, old, new)
        for commit, why in self.commits():
            name = f"{commit[:12]}, {why}"
            self.lay_out(commit)
            graph = f"at-{commit[:12]}"
            if self.build(f"{name}: build", graph) is None:
                continue
            db = str(self.work / graph / "graph.db")
            for command, args in (("diff-impact", [f"{commit}^..{commit}"]), ("pr", ["--base", f"{commit}^", "--head", commit])):
                said = self.cli(f"{name}: {command}", command, *args, "--db", db, "--json")
                out["answers"][f"{name}: {command}"] = None if said is None else json.loads(said[said.index("{") :])
        return out

    def steps(self) -> list[tuple[str, str, str]]:
        """The updates: over the last commits before the pinned one, and each that is named."""
        back = self.git("rev-list", "--first-parent", f"-n{self.project.get('back', 20) + 1}", self.project["sha"]).split()
        named = [(step["new"], step["old"], step["why"]) for step in self.project.get("updates", ())]
        return [(self.project["sha"], back[-1], f"the last {len(back) - 1} commits"), *named]


def main() -> None:
    asked = argparse.ArgumentParser()
    asked.add_argument("project")
    asked.add_argument("tree", type=Path)
    asked.add_argument("out", type=Path)
    asked.add_argument("--than", type=Path)
    args = asked.parse_args()
    known = {each["name"]: each for each in json.loads((HERE / "projects.json").read_text())}
    than = json.loads(gzip.decompress(args.than.read_bytes())) if args.than else {}
    with tempfile.TemporaryDirectory(prefix="gate-", ignore_cleanup_errors=True) as work:
        side = Side(known[args.project], args.tree.resolve(), than, Path(work).resolve())
        said = side.all()
    args.out.write_bytes(gzip.compress(json.dumps(said).encode(), mtime=0))
    for name, ran in said["ran"].items():
        print(f"{ran['end']:7} {ran['cpu']:8.2f} s {ran['mib']:6} MiB  {name}")


if __name__ == "__main__":
    main()
