"""Go call graph for impact tasks: a ``golang.org/x/tools/cmd/callgraph -algo=static`` TSV -> normalized call-graph JSON.

The oracle is the Go toolchain's own SSA call graph, never code-intel. Make the TSV in the module root with (x/tools
v0.54.0's template has no ``.Pos``; the position is ``Filename:Line:Column``, the column of the call's ``(``)

    callgraph -algo=static -test \\
        -format='{{.Caller}}\\t{{.Callee}}\\t{{.Filename}}:{{.Line}}:{{.Column}}\\t{{.Description}}' ./... > static.tsv

and convert it with

    python -m eval.agent_ab.callgraph_go --repo CHECKOUT --tsv static.tsv --fixture chi \\
        --repo-url https://github.com/go-chi/chi --sha <40 hex> --oracle '...' --made-by '...' --out chi.json

What the adapter adds to the TSV (which names functions but does not say where they are defined):

  defs    every ``func`` declaration of the module's packages the oracle analysed, read with ``go/ast`` by a small Go
          program (run with ``go run``; stdlib only). A file is analysed when ``./...`` reaches its directory (no ``_``
          or ``.`` prefix, not ``testdata``/``vendor``, not a nested module) and ``go/build`` matches it for this
          GOOS/GOARCH; the others are listed in ``stats.files_not_analysed`` with the reason, since calls in them are
          not in the oracle.
  calls   one row per call site (the TSV's position, deduplicated across a package's test variant, which repeats
          every site of the package, and across generic instantiations) whose caller and callee are first-party. The
          caller is the ``func`` declaration whose span holds the site, so closures (``F$1``) and user ``init``
          functions fold into their enclosing declaration without trusting name arithmetic; the TSV's caller name is
          cross-checked against it (``stats.notes``).

Names are normalised as in ``eval/oracle/go_truth.py``: ``(*pkg.T).M`` -> ``T.M``, generic ``[...]`` dropped (repeatedly,
so nested type arguments go too), ``$bound``/``$thunk`` wrappers name their method. Dropped, with the reason: calls to a
closure (``F$1``; the closure folds into its caller), calls to the synthetic package initialiser ``pkg.init``, sites
outside every ``func`` declaration (package variable initialisers) and sites without a source position.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from eval.agent_ab.callgraph_format import (
    Call,
    Def,
    DefDraft,
    Graph,
    SourceFiles,
    name_defs,
    provenance_parser,
    run_cli,
)

# -- go/ast helper ----------------------------------------------------------------------------------------------------

# Prints one JSON line per .go file under the module root: why `go list ./...` would leave it out ("" = analysed) and
# its func declarations, spanning the `func` keyword to the closing brace. Stdlib only, so `go run` downloads nothing.
GO_DEFS_HELPER = r"""package main

import (
	"encoding/json"
	"go/ast"
	"go/build"
	"go/parser"
	"go/token"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

type def struct {
	Recv    string `json:"recv"`
	Name    string `json:"name"`
	Line    int    `json:"line"`
	Col     int    `json:"col"`
	EndLine int    `json:"end_line"`
	EndCol  int    `json:"end_col"`
}

type file struct {
	File   string `json:"file"`
	Pkg    string `json:"pkg"`
	Skip   string `json:"skip"`
	Defs   []def  `json:"defs"`
	Errors string `json:"errors,omitempty"`
}

// dirSkip says why ./... does not reach a directory ("" = it does); a skipped parent skips its children.
func dirSkip(path, name, parent string) string {
	switch {
	case parent != "":
		return parent
	case strings.HasPrefix(name, "_") || strings.HasPrefix(name, "."):
		return "dir_ignored_by_dot_dot_dot"
	case name == "testdata" || name == "vendor":
		return "dir_" + name
	}
	if _, err := os.Stat(filepath.Join(path, "go.mod")); err == nil {
		return "nested_module"
	}
	return ""
}

// fileSkip says why the package loader leaves a file of a reached directory out (GOOS/GOARCH, build tags).
func fileSkip(path string) string {
	ok, err := build.Default.MatchFile(filepath.Dir(path), filepath.Base(path))
	switch {
	case err != nil:
		return "build_error"
	case !ok:
		return "build_constraints"
	}
	return ""
}

func recvName(e ast.Expr) string {
	switch t := e.(type) {
	case *ast.StarExpr:
		return recvName(t.X)
	case *ast.ParenExpr:
		return recvName(t.X)
	case *ast.IndexExpr:
		return recvName(t.X)
	case *ast.IndexListExpr:
		return recvName(t.X)
	case *ast.Ident:
		return t.Name
	}
	return ""
}

func parseDefs(path string, f *file) {
	fset := token.NewFileSet()
	af, err := parser.ParseFile(fset, path, nil, parser.SkipObjectResolution)
	if err != nil {
		f.Errors = err.Error()
	}
	if af == nil {
		return
	}
	f.Pkg = af.Name.Name
	for _, decl := range af.Decls {
		fd, ok := decl.(*ast.FuncDecl)
		if !ok {
			continue
		}
		recv := ""
		if fd.Recv != nil && len(fd.Recv.List) > 0 {
			recv = recvName(fd.Recv.List[0].Type)
		}
		p, e := fset.Position(fd.Pos()), fset.Position(fd.End())
		f.Defs = append(f.Defs, def{recv, fd.Name.Name, p.Line, p.Column, e.Line, e.Column})
	}
}

func main() {
	root, _ := filepath.Abs(os.Args[1])
	enc := json.NewEncoder(os.Stdout)
	skips := map[string]string{}
	filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil || path == root {
			return nil
		}
		if d.IsDir() {
			if d.Name() == ".git" {
				return filepath.SkipDir
			}
			skips[path] = dirSkip(path, d.Name(), skips[filepath.Dir(path)])
			return nil
		}
		if !strings.HasSuffix(path, ".go") {
			return nil
		}
		rel, _ := filepath.Rel(root, path)
		f := file{File: filepath.ToSlash(rel), Skip: skips[filepath.Dir(path)], Defs: []def{}}
		if f.Skip == "" {
			f.Skip = fileSkip(path)
		}
		parseDefs(path, &f)
		return enc.Encode(f)
	})
}
"""


@dataclass(frozen=True)
class FuncDecl:
    """One func declaration as go/ast sees it: ``line``/``col`` at the ``func`` keyword, ``end_*`` at its ``}``."""

    recv: str  # receiver type name without `*` or type parameters; "" for a function
    name: str
    line: int
    col: int
    end_line: int
    end_col: int

    @property
    def qual(self) -> str:
        """``Type.Method`` or ``Func``."""
        return f"{self.recv}.{self.name}" if self.recv else self.name


@dataclass
class GoFile:
    """One .go file of the checkout and whether ``./...`` analyses it."""

    file: str  # repo-relative, forward slashes
    pkg: str  # package clause name (``foo_test`` for an external test package)
    skip: str  # why ./... does not analyse it ("" = analysed)
    decls: list[FuncDecl]

    @classmethod
    def from_json(cls, rec: dict) -> GoFile:
        """A line of the go/ast helper's output; a file Go cannot parse is an error, not a file without functions."""
        if rec.get("errors"):
            raise ValueError(f"go parse error in {rec['file']}: {rec['errors']}")
        return cls(
            rec["file"],
            rec["pkg"],
            rec["skip"],
            [FuncDecl(**d) for d in rec["defs"] or []],
        )


def list_go_files(repo: Path, go: str = "go") -> list[GoFile]:
    """Every .go file of the checkout with its func declarations, read by go/ast."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "godefs.go"
        src.write_text(GO_DEFS_HELPER)
        env = {**os.environ, "GOFLAGS": "", "GO111MODULE": "on", "GOWORK": "off"}
        try:
            out = subprocess.run(
                [go, "run", str(src), str(repo)],
                capture_output=True,
                text=True,
                check=True,
                cwd=tmp,
                env=env,
            ).stdout
        except subprocess.CalledProcessError as e:
            raise ValueError(f"the go/ast helper failed: {e.stderr.strip()[-2000:]}") from e
    return [GoFile.from_json(json.loads(line)) for line in out.splitlines()]


# -- names ------------------------------------------------------------------------------------------------------------

_METHOD = re.compile(r"^\(\*?(?P<pkg>.+)\.(?P<type>[^.()]+)\)\.(?P<name>[^.()]+)$")
# callee names that are no call row, and why: a closure folds into its caller (calling it is no edge between
# declarations); pkg.init / pkg.init#N only run at package initialisation, which no source line calls
_CALLEE_DROPS = (
    (re.compile(r"\$\d+$"), "closure_callee"),
    (re.compile(r"^[^()]*\.init(?:#\d+)?$"), "package_initializer_callee"),
)


def strip_type_args(name: str) -> str:
    """``pkg.F[[]int]`` -> ``pkg.F``: drop bracketed type arguments, innermost first, until none are left."""
    prev = None
    while prev != name:
        prev, name = name, re.sub(r"\[[^\[\]]*\]", "", name)
    return name


def caller_key(raw: str) -> str:
    """A TSV function name reduced to the declaration it belongs to: closures ``$N``, wrappers ``$bound``/``$thunk``
    and the ``#N`` of user init functions go."""
    name = re.sub(r"(\$\d+)+$", "", strip_type_args(raw.strip()))
    return re.sub(r"#\d+$", "", re.sub(r"\$(?:bound|thunk)$", "", name))


def callee_name(raw: str) -> tuple[str, str]:
    """(normalised callee, why it gets no call row or "")."""
    name = strip_type_args(raw.strip())
    reason = next((why for pattern, why in _CALLEE_DROPS if pattern.search(name)), "")
    return (name if reason else re.sub(r"\$(?:bound|thunk)$", "", name)), reason


def split_name(name: str, packages: set[str]) -> tuple[str, str] | None:
    """A function name -> (import path, qual) when the function belongs to one of ``packages``, else None.

    ``(*github.com/a/b.T).M`` -> (github.com/a/b, T.M); ``github.com/a/b.F`` -> (github.com/a/b, F). The import path
    is the longest known package prefixing the name, since import paths may contain dots (``gopkg.in/yaml.v3``)."""
    name = caller_key(name)
    m = _METHOD.match(name)
    if m:
        return (m["pkg"], f"{m['type']}.{m['name']}") if m["pkg"] in packages else None
    pkg = max((p for p in packages if name.startswith(p + ".")), key=len, default=None)
    qual = name[len(pkg) + 1 :] if pkg else ""
    return (pkg, qual) if pkg and qual and "." not in qual else None


# -- the module -------------------------------------------------------------------------------------------------------


def module_path(repo: Path) -> str:
    """The module path in the checkout's go.mod."""
    m = re.search(r"^module\s+(\S+)", (repo / "go.mod").read_text(), re.MULTILINE)
    if not m:
        raise ValueError(f"no module line in {repo / 'go.mod'}")
    return m.group(1).strip('"')


def import_path(module: str, rel_file: str, pkg: str) -> str:
    """The import path callgraph prints for a file's package (external test packages end in ``_test``)."""
    directory = rel_file.rpartition("/")[0]
    path = f"{module}/{directory}" if directory else module
    return path + "_test" if pkg.endswith("_test") else path


def is_test_file(rel: str) -> bool:
    """Go test code: ``_test.go`` files and anything under ``examples/`` or ``_examples/``."""
    return rel.endswith("_test.go") or bool({"_examples", "examples"} & set(rel.split("/")[:-1]))


@dataclass
class Declarations:
    """The analysed module's func declarations, found by name (for callees) and by position (for callers)."""

    defs: list[Def]
    by_name: dict[tuple[str, str], list[Def]]
    spans: dict[str, list[tuple[tuple[int, int], tuple[int, int], Def]]]
    packages: set[str]
    by_id: dict[str, Def] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_id = {d["id"]: d for d in self.defs}

    @classmethod
    def of(cls, files: list[GoFile], module: str) -> Declarations:
        """The declarations of the files ``./...`` analyses (callgraph has no calls from the others)."""
        analysed = [f for f in files if not f.skip]
        pairs = [(f, d) for f in analysed for d in f.decls]
        defs = name_defs(DefDraft(f.file, d.qual, d.line, d.end_line, is_test_file(f.file)) for f, d in pairs)
        by_name, spans = defaultdict(list), defaultdict(list)
        for rec, (f, d) in zip(defs, pairs, strict=True):
            by_name[(import_path(module, f.file, f.pkg), d.qual)].append(rec)
            spans[f.file].append(((d.line, d.col), (d.end_line, d.end_col), rec))
        return cls(
            defs,
            dict(by_name),
            dict(spans),
            {import_path(module, f.file, f.pkg) for f in analysed},
        )

    def enclosing(self, rel: str, line: int, col: int) -> Def | None:
        """The declaration whose span holds a position (Go func declarations do not nest)."""
        return next(
            (rec for start, end, rec in self.spans.get(rel, []) if start <= (line, col) <= end),
            None,
        )

    def named(self, name: str) -> tuple[str, str] | None:
        """(import path, qual) of a callgraph function name in this module, else None."""
        return split_name(name, self.packages)

    def defs_named(self, name: str) -> list[Def]:
        """The declarations a callgraph function name means: none outside the module, several only for Go's
        repeatable ``init``."""
        key = self.named(name)
        return self.by_name.get(key, []) if key else []


# -- conversion -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Edge:
    """One TSV row: caller and callee as callgraph prints them, the call's ``file:line:column``."""

    caller: str
    callee: str
    position: str

    @property
    def site_key(self) -> tuple[str, str, str]:
        """Rows with one key are one call site (a test variant or generic instance repeats the row)."""
        return self.position, caller_key(self.caller), callee_name(self.callee)[0]


def read_edges(lines: Iterable[str]) -> Iterator[Edge]:
    """The TSV's rows; a line with fewer than 3 columns is no edge."""
    for raw in lines:
        cols = raw.rstrip("\n").split("\t")
        if len(cols) >= 3:
            yield Edge(cols[0], cols[1], cols[2].strip())


def scope_note(edge: Edge, decls: Declarations) -> str:
    """Why an edge is outside the graph ("" = caller and callee are both first-party)."""
    if decls.named(callee_name(edge.callee)[0]) is None:
        return "callee_not_first_party"
    if decls.named(edge.caller) is None:  # e.g. the generated test main, or a stdlib generic instantiated with our type
        return "caller_not_first_party"
    return ""


def resolve(edge: Edge, decls: Declarations, root: str, source: SourceFiles) -> Call | str:
    """The call row for a first-party edge, or why it has none."""
    callee, reason = callee_name(edge.callee)
    if reason:
        return reason
    m = re.fullmatch(r"(?P<path>.*):(?P<line>\d+):(?P<col>\d+)", edge.position)
    if m is None or m["line"] == "0":
        return "no_source_position"
    if not m["path"].startswith(root):
        return "call_site_outside_module"
    rel, line = m["path"][len(root) :], int(m["line"])
    caller = decls.enclosing(rel, line, int(m["col"]))
    if caller is None:
        return "outside_func_declaration"  # a package-level var initialiser (callgraph: pkg.init or pkg.init$N)
    callees = decls.defs_named(callee)
    if len(callees) != 1:
        return "callee_def_ambiguous" if callees else "callee_def_not_found"
    return source.call(caller, callees[0], rel, line)


@dataclass
class CallSites:
    """Edges turned into call rows, one per call site; what has no row is counted, by reason."""

    decls: Declarations
    root: str  # the analysed checkout, "/"-terminated
    source: SourceFiles
    calls: list[Call] = field(default_factory=list)
    dropped: Counter = field(default_factory=Counter)  # first-party sites without a row
    notes: Counter = field(default_factory=Counter)  # edges outside the graph, repeats, name doubts
    seen: set[tuple[str, str, str]] = field(default_factory=set)

    def add(self, edge: Edge) -> None:
        """Count the edge as a note, a drop or a call row."""
        note = scope_note(edge, self.decls) or ("duplicate_site_rows" if edge.site_key in self.seen else "")
        if note:
            self.notes[note] += 1
            return
        self.seen.add(edge.site_key)
        row = resolve(edge, self.decls, self.root, self.source)
        if isinstance(row, str):
            self.dropped[row] += 1
            return
        self.calls.append(row)
        named = self.decls.named(edge.caller)
        if named and named[1] != self.decls.by_id[row["caller"]]["qual"]:  # the position wins; count the doubt
            self.notes["caller_name_differs_from_enclosing_decl"] += 1


def coverage(files: list[GoFile]) -> dict:
    """Which files the oracle analysed: calls in the others are not in the graph."""
    skipped = [f for f in files if f.skip]
    return {
        "files_analysed": len(files) - len(skipped),
        "files_not_analysed": dict(sorted(Counter(f.skip for f in skipped).items())),
        "files_not_analysed_list": sorted(f"{f.file} ({f.skip})" for f in skipped),
    }


def build(
    lines: Iterable[str],
    files: list[GoFile],
    module: str,
    analysed_root: str,
    source: SourceFiles,
) -> Graph:
    """The call graph of callgraph TSV rows over the checkout's func declarations. ``analysed_root`` is the absolute
    directory the TSV's positions start with (the checkout callgraph ran in)."""
    decls = Declarations.of(files, module)
    sites = CallSites(decls, analysed_root.rstrip("/") + "/", source)
    for edge in read_edges(lines):
        sites.add(edge)
    return Graph("go", decls.defs, sites.calls, sites.dropped, sites.notes, coverage(files))


def convert(args: argparse.Namespace) -> Graph:
    """The graph for the CLI's ``--repo`` and ``--tsv``."""
    repo = args.repo.resolve()
    with args.tsv.open(errors="replace") as fh:
        return build(
            fh,
            list_go_files(repo, args.go),
            module_path(repo),
            args.analysed_root or str(repo),
            SourceFiles(repo),
        )


def main(argv: list[str] | None = None) -> int:
    """CLI: write the normalized JSON; exit code 2 with one stderr line on failure."""
    ap = provenance_parser(__doc__)
    ap.add_argument(
        "--repo",
        required=True,
        type=Path,
        help="checkout of the module (go.mod at its root)",
    )
    ap.add_argument(
        "--tsv",
        required=True,
        type=Path,
        help="callgraph -algo=static output (4 tab-separated columns)",
    )
    ap.add_argument(
        "--analysed-root",
        help="absolute dir the TSV positions start with (default: --repo, resolved)",
    )
    ap.add_argument("--go", default="go", help="the go command that runs the go/ast helper")
    return run_cli(ap, convert, argv)


if __name__ == "__main__":
    raise SystemExit(main())
