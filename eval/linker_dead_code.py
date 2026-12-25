"""Grade C dead code against the linker (decisions 0007 and 0060).

A linker that puts each function in a section of its own and removes the unused ones (`-ffunction-sections`,
`--gc-sections`) decides reachability itself, from the program's entry and the symbols it must export, through every
reference, by call or by address. Its `--print-gc-sections` log is therefore an oracle that never reads the graph.
gcc and GNU ld run on Linux, so the build is a separate step. It compiles each translation unit with `-O0 -g
-ffunction-sections -fdata-sections -fkeep-static-functions -fkeep-inline-functions -fno-inline`, links each program
with `-Wl,--gc-sections -Wl,--print-gc-sections`, reads each function's section from `objdump -t` and its file and
line from `nm -l`, and writes, per program, one JSON line per function copy:
`{"object", "name", "binding", "file", "line", "section", "per_function_section", "links": {link: kept|removed|absent}}`
(`file` and `line` from the debug info, `links` one verdict per program linked).

    python -m eval.linker_dead_code score --functions lua-functions.jsonl --graph <out> --variant roots
    python -m eval.linker_dead_code plant --repo <repo> --dest <copy>     # planted dead code (decision 0007)

A variant names the links that count: `roots` (each program linked with only its true roots: `main`, and a
library's installed API forced live) or `shipped` (the project's own export flags, which keep every global).
A function the build compiled is dead when every link holding its object removed every copy of it (a header's
`static inline` function has one copy per object). A function in no linked object is not graded.

Verdicts for each C function code-intel judged:
- confirmed dead: code-intel calls it dead and the linker removed it (true positive), or kept it (false positive);
- precision = true positives / graded dead flags; recall = the linker's dead functions code-intel calls dead.
Flags on functions the build did not compile (another platform's file, a vendored library it does not build) are
counted apart, as ungraded.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph_diff import load_graph
from code_intel.tests.hermetic_git import GIT_SETTINGS


@dataclass(frozen=True)
class Compiled:
    """One function the build compiled, by where its name is written, and the linker's verdict on it."""

    file: str
    line: int
    name: str
    dead: bool


def _counted(row: dict, variant: str) -> list[str]:
    """A function copy's verdicts in the links of ``variant`` that hold its object; none for a copy that cannot be
    graded (no section of its own, or no line in the repository)."""
    if not row.get("per_function_section") or not row.get("file") or str(row["file"]).startswith(".."):
        return []
    links = row["links"].items()
    return [v for link, v in links if (link == variant or link.endswith("." + variant)) and v != "absent"]


def load_truth(path: Path, variant: str) -> dict[tuple[str, str], list[Compiled]]:
    """(file, name) -> the compiled definitions there, each dead or not under the links of ``variant``: dead when every
    link holding a copy removed it."""
    verdicts: dict[tuple[str, int, str], list[str]] = defaultdict(list)
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            verdicts[(row["file"], int(row["line"] or 0), row.get("bare") or row["name"])] += _counted(row, variant)
    out: dict[tuple[str, str], list[Compiled]] = defaultdict(list)
    for (file, line, name), linked in verdicts.items():
        if linked:
            out[(file, name)].append(Compiled(file, line, name, all(v == "removed" for v in linked)))
    return out


@dataclass(frozen=True)
class Judged:
    """A C function dead code judged, as the graph has it."""

    file: str
    name: str
    start: int
    end: int
    status: str


def _judged(graph, mount: str, language: str) -> dict[str, Judged]:
    out = {}
    for n in graph.iter_nodes():
        meta = n.metadata or {}
        if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or meta.get("language") != language or "dead_status" not in meta:
            continue
        rel = n.file_path.removeprefix(mount) if mount else n.file_path
        out[n.id] = Judged(rel, n.name, n.start_line or 0, n.end_line or n.start_line or 0, meta["dead_status"])
    return out


def _match(judged: dict[str, Judged], truth: dict) -> dict[str, Compiled]:
    """Each judged function the build compiled: the definition of its name in its file whose line is in its span."""
    out = {}
    for nid, j in judged.items():
        found = [c for c in truth.get((j.file, j.name), ()) if j.start <= c.line <= j.end]
        if len(found) == 1:
            out[nid] = found[0]
    return out


def _ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


@dataclass
class Grade:
    """The confirmed-dead tier against the linker: true and false positives, the linker's dead functions code-intel
    keeps alive, and flags on functions the build did not compile."""

    tp: list[str]
    fp: list[str]
    missed: list[str]
    ungraded: list[str]

    @classmethod
    def of(cls, judged: dict[str, Judged], matched: dict[str, Compiled]) -> Grade:
        flagged = {nid for nid, j in judged.items() if j.status == "dead"}
        graded = flagged & matched.keys()
        linker_dead = {nid for nid, c in matched.items() if c.dead}
        return cls(sorted(graded & linker_dead), sorted(graded - linker_dead), sorted(linker_dead - flagged), sorted(flagged - graded))

    def report(self, judged: dict[str, Judged]) -> dict:
        return {
            "linker_dead_matched": len(self.tp) + len(self.missed),
            "flagged_dead": len(self.tp) + len(self.fp) + len(self.ungraded),
            "true_positives": len(self.tp),
            "false_positives": len(self.fp),
            "precision": _ratio(len(self.tp), len(self.tp) + len(self.fp)),
            "recall": _ratio(len(self.tp), len(self.tp) + len(self.missed)),
            "missed_by_status": dict(Counter(judged[nid].status for nid in self.missed)),
            "flagged_ungraded_by_dir": dict(Counter(posixpath.dirname(judged[n].file) or "." for n in self.ungraded).most_common()),
        }


def score(
    functions: Path,
    graph,
    variant: str = "roots",
    mount: str = "",
    detail: Path | None = None,
    language: str = "c",
    skip: tuple[str, ...] = (),
) -> dict:
    """The grade of a loaded graph's dead code in ``language`` (c, cpp) against the job's verdicts for ``variant``. A
    C++ function copy is named by the last part of its demangled name (`bare`: `SetFrom`). Functions under the folders
    in ``skip`` are not graded: a vendored library linked as an archive the job does not scan (redis's deps/), whose
    header functions would show only their unused copies in the program's own objects."""
    judged = _judged(graph, mount, language)
    skipped = {nid for nid, j in judged.items() if _under(j.file, skip)}
    matched = {nid: c for nid, c in _match(judged, load_truth(functions, variant)).items() if nid not in skipped}
    g = Grade.of(judged, matched)
    if detail is not None:
        rows = {"false_positives": g.fp, "missed": g.missed, "true_positives": g.tp}
        detail.write_text(json.dumps({k: [list(vars(judged[n]).values()) for n in v] for k, v in rows.items()}, indent=1))
    counts = {"judged": len(judged), "compiled_and_matched": len(matched), "skipped": len(skipped)}
    return {"variant": variant, **counts, **g.report(judged)}


def _under(path: str, folders: tuple[str, ...]) -> bool:
    return any(path.startswith(f.rstrip("/") + "/") for f in folders)


# -- planted dead code (decision 0007): each shape is dead by construction; the linker confirms every plant ---------
# {i} numbers the plant; each shape lists the functions it plants, all dead
_SHAPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "static": ("static int plant{i}_s(int x) {{ return x + {i}; }}", ("plant{i}_s",)),
    "chain": (
        "static int plant{i}_b(int x) {{ return x * {i}; }}\nstatic int plant{i}_a(int x) {{ return plant{i}_b(x) + 1; }}",
        ("plant{i}_a", "plant{i}_b"),
    ),
    "cycle": (
        "static int plant{i}_q(int n);\nstatic int plant{i}_p(int n) {{ return n > 0 ? plant{i}_q(n - 1) : {i}; }}\n"
        "static int plant{i}_q(int n) {{ return n > 0 ? plant{i}_p(n - 1) : 0; }}",
        ("plant{i}_p", "plant{i}_q"),
    ),
    "global": ("int plant{i}_g(void);\nint plant{i}_g(void) {{ return {i}; }}", ("plant{i}_g",)),
    "value_in_dead": (
        "struct plant{i}_box {{ void (*f)(int); }};\nstatic void plant{i}_cb(int s) {{ (void)s; }}\n"
        "static struct plant{i}_box plant{i}_use(void) {{ struct plant{i}_box b = {{ plant{i}_cb }}; return b; }}",
        ("plant{i}_cb", "plant{i}_use"),
    ),
    "table_in_dead": (
        "static int plant{i}_h(void) {{ return {i}; }}\n"
        "static int plant{i}_t(int k) {{ static int (*const tab[])(void) = {{ plant{i}_h }}; return k ? tab[0]() : 0; }}",
        ("plant{i}_h", "plant{i}_t"),
    ),
    "macro_only": (
        "#define PLANT{i}_CALL(x) plant{i}_m(x)\nstatic int plant{i}_m(int x) {{ return x - {i}; }}\n"
        "static int plant{i}_mu(int x) {{ return PLANT{i}_CALL(x); }}",
        ("plant{i}_m", "plant{i}_mu"),
    ),
}


_SOURCES = frozenset({".c", ".cc", ".cpp", ".cxx"})


def _compiled(compdb: Path, repo: Path, under: str) -> list[str]:
    """The C and C++ files a compile database compiles, from the repository root, under a folder: the plants are C
    that a C++ compiler reads as well."""
    root = repo.resolve()
    out = set()
    for r in json.loads(compdb.read_text(encoding="utf-8")):
        full = (Path(r["directory"]) / r["file"]).resolve()
        if full.suffix in _SOURCES and full.is_relative_to(root) and str(full.relative_to(root)).startswith(under):
            out.add(str(full.relative_to(root)))
    return sorted(out)


def plant(repo: Path, dest: Path, files: list[str], count: int = 56) -> list[dict]:
    """Copy ``repo`` to ``dest`` (a fresh git repository) and append dead functions to its compiled files, shape after
    shape, until ``count`` functions are planted. Writes ``plants.json`` and ``plants.patch`` beside ``dest``."""
    import os
    import shutil
    import subprocess

    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}  # no user's git settings
    repo, dest = repo.resolve(), dest.resolve()

    for old in (dest, dest.parent / (dest.name + ".gitdir")):
        if old.exists():
            shutil.rmtree(old)
    shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
    planted: list[dict] = []
    added: dict[str, str] = defaultdict(str)
    shapes = list(_SHAPES)
    i = 0
    while len(planted) < count:
        shape, rel = shapes[i % len(shapes)], files[(i * 7) % len(files)]
        text, names = _SHAPES[shape]
        added[rel] += "\n" + text.format(i=i) + "\n"
        planted += [{"file": rel, "name": n.format(i=i), "shape": shape} for n in names]
        i += 1
    for rel, text in added.items():
        with (dest / rel).open("a", encoding="utf-8") as fh:
            fh.write(f"\n/* planted dead code (eval/linker_dead_code.py) */{text}")
    (dest.parent / f"{dest.name}.plants.json").write_text(json.dumps(planted, indent=1))
    patch = "".join(
        subprocess.run(["git", "diff", "--no-index", "--", str(repo / rel), str(dest / rel)], capture_output=True, text=True, env=env)
        .stdout.replace(f"a{repo / rel}", f"a/{rel}")
        .replace(f"b{dest / rel}", f"b/{rel}")
        for rel in sorted(added)
    )
    (dest.parent / f"{dest.name}.plants.patch").write_text(patch.replace(f"{repo}/", "a/").replace(f"{dest}/", "b/"))
    git = ["git", "-c", "user.name=plant", "-c", "user.email=plant@example.com", "-c", "commit.gpgsign=false"]
    # the git data sits beside the copy, as `--separate-git-dir` puts it: some sandboxes refuse writes into a `.git/`
    init = ["git", "init", "-q", f"--separate-git-dir={dest.parent / (dest.name + '.gitdir')}"]
    for cmd in (init, ["git", "add", "-A"], [*git, "commit", "-q", "-m", "planted"]):
        subprocess.run(cmd, cwd=dest, check=True, env=env)
    return planted


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.linker_dead_code", description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("score", help="grade a graph's C dead code against the linker's verdicts")
    sc.add_argument("--functions", type=Path, required=True, help="the job's <repo>-functions.jsonl")
    sc.add_argument("--graph", required=True, help="the directory code-intel built the graph into")
    sc.add_argument("--variant", default="roots", choices=("roots", "shipped"))
    sc.add_argument("--mount", default="", help="the graph's path prefix for the repository, if any")
    sc.add_argument("--language", default="c", choices=("c", "cpp"))
    sc.add_argument("--detail", type=Path, help="write the false positives, misses and true positives here")
    sc.add_argument("--skip-dir", action="append", default=[], help="a folder whose functions are not graded (repeatable)")
    pl = sub.add_parser("plant", help="copy a repository with dead C functions planted (decision 0007)")
    pl.add_argument("--repo", type=Path, required=True)
    pl.add_argument("--dest", type=Path, required=True, help="the planted copy: plants.json and plants.patch beside it")
    pl.add_argument("--compdb", type=Path, required=True, help="compile_commands.json: only compiled files get plants")
    pl.add_argument("--under", default="", help="only files under this folder of the repository (redis: src/)")
    pl.add_argument("--count", type=int, default=56)
    args = ap.parse_args(argv)
    if args.cmd == "score":
        graph = load_graph(args.graph)
        print(
            json.dumps(score(args.functions, graph, args.variant, args.mount, args.detail, args.language, tuple(args.skip_dir)), indent=1)
        )
    elif args.cmd == "plant":
        found = plant(args.repo, args.dest, _compiled(args.compdb, args.repo, args.under), args.count)
        print(json.dumps({"plants": len(found), "files": len({p["file"] for p in found}), "dest": str(args.dest)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
