// Command go_breaks applies one edit at a time to a Go module, in memory, and prints every place that no longer
// type-checks.
//
//	go_breaks REPO [WORKERS] < edits.jsonl > breaks.jsonl
//
// An edit names a function, method, interface method or type by file, line and name, and one change to it:
//
//	param   a required first parameter is added
//	type    the first parameter's type changes, or the first result's when there is no parameter
//	remove  the name is gone: a declaration is renamed, so its own body still type-checks; an interface's method is cut
//
// The first line lists the module's files that the build compiles.
//
// The module is loaded once, test files included. For each edit the packages that hold the file and every package that
// imports them, directly or not, are checked again from source. go/types reports all errors, without the limit a
// compiler run has. Nothing is written to the repository.
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"go/types"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"

	"golang.org/x/tools/go/packages"
)

type edit struct {
	ID   string `json:"id"`
	File string `json:"file"`
	Line int    `json:"line"`
	Name string `json:"name"`
	Edit string `json:"edit"`
}

type place struct {
	File string `json:"file"`
	Line int    `json:"line"`
	Msg  string `json:"msg"`
}

type outcome struct {
	ID      string  `json:"id"`
	Edit    string  `json:"edit"`
	Skipped string  `json:"skipped,omitempty"`
	Breaks  []place `json:"breaks"`
}

const newType = "chan struct{ oracleOnly int }" // no value in the module has it

type module struct {
	root     string
	fset     *token.FileSet
	pkgs     []*packages.Package // dependencies first, other modules' too: one of them may import this module
	users    map[*packages.Package][]*packages.Package
	baseline map[string]bool
}

func main() {
	root, err := filepath.EvalSymlinks(os.Args[1])
	fail(err)
	root, err = filepath.Abs(root)
	fail(err)
	workers := 4
	if len(os.Args) > 2 {
		workers, err = strconv.Atoi(os.Args[2])
		fail(err)
	}
	m := load(root)
	var edits []edit
	for in := bufio.NewScanner(os.Stdin); in.Scan(); {
		var e edit
		fail(json.Unmarshal(in.Bytes(), &e))
		edits = append(edits, e)
	}
	out := make([]outcome, len(edits))
	next := make(chan int)
	var wg sync.WaitGroup
	for range workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range next {
				out[i] = m.apply(edits[i])
			}
		}()
	}
	for i := range edits {
		next <- i
	}
	close(next)
	wg.Wait()
	enc := json.NewEncoder(os.Stdout)
	fail(enc.Encode(map[string][]string{"files": m.files()}))
	for _, o := range out {
		fail(enc.Encode(o))
	}
}

func fail(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "go_breaks:", err)
		os.Exit(2)
	}
}

func load(root string) *module {
	m := &module{root: root, fset: token.NewFileSet(), users: map[*packages.Package][]*packages.Package{}, baseline: map[string]bool{}}
	mode := packages.NeedName | packages.NeedFiles | packages.NeedCompiledGoFiles | packages.NeedImports | packages.NeedDeps |
		packages.NeedTypes | packages.NeedSyntax | packages.NeedTypesInfo | packages.NeedTypesSizes | packages.NeedModule
	roots, err := packages.Load(&packages.Config{Mode: mode, Dir: root, Fset: m.fset, Tests: true}, "./...")
	fail(err)
	packages.Visit(roots, nil, func(p *packages.Package) {
		if strings.HasSuffix(p.ID, ".test") { // the test binary's own main package
			return
		}
		m.pkgs = append(m.pkgs, p)
		for _, dep := range p.Imports {
			m.users[dep] = append(m.users[dep], p)
		}
		for _, e := range p.TypeErrors {
			m.baseline[m.key(e)] = true
		}
	})
	fmt.Fprintf(os.Stderr, "packages %d, errors before any edit %d\n", len(m.pkgs), len(m.baseline))
	return m
}

func (m *module) rel(name string) (string, bool) {
	r, err := filepath.Rel(m.root, name)
	return filepath.ToSlash(r), err == nil && !strings.HasPrefix(r, "..")
}

// files lists the module's files that this build compiles: nothing is said about any other.
func (m *module) files() []string {
	seen := map[string]bool{}
	for _, p := range m.pkgs {
		for _, name := range p.CompiledGoFiles {
			if rel, ok := m.rel(name); ok {
				seen[rel] = true
			}
		}
	}
	return slices.Sorted(maps.Keys(seen))
}

func (m *module) key(e types.Error) string {
	at := e.Fset.Position(e.Pos)
	return fmt.Sprint(at.Filename, ":", at.Line, ":", e.Msg)
}

func (m *module) apply(e edit) outcome {
	o := outcome{ID: e.ID, Edit: e.Edit, Breaks: []place{}}
	path := filepath.Join(m.root, filepath.FromSlash(e.File))
	source, err := os.ReadFile(path)
	if err != nil {
		o.Skipped = err.Error()
		return o
	}
	changed, why := change(string(source), e)
	if why != "" {
		o.Skipped = why
		return o
	}
	file, err := parser.ParseFile(m.fset, path, changed, parser.SkipObjectResolution)
	if err != nil {
		o.Skipped = "the edit does not parse: " + err.Error()
		return o
	}
	again := map[*packages.Package]bool{}
	var mark func(*packages.Package)
	mark = func(p *packages.Package) {
		if !again[p] {
			again[p] = true
			for _, user := range m.users[p] {
				mark(user)
			}
		}
	}
	for _, p := range m.pkgs {
		for _, name := range p.CompiledGoFiles {
			if name == path {
				mark(p)
			}
		}
	}
	if len(again) == 0 {
		o.Skipped = "no package of this build holds the file"
		return o
	}
	fresh, seen := map[*packages.Package]*types.Package{}, map[place]bool{}
	for _, p := range m.pkgs {
		if !again[p] {
			continue
		}
		files := make([]*ast.File, len(p.Syntax))
		for i, f := range p.Syntax {
			files[i] = f
			if m.fset.File(f.FileStart).Name() == path {
				files[i] = file
			}
		}
		conf := types.Config{
			Sizes: p.TypesSizes,
			Error: func(err error) {
				if te, ok := err.(types.Error); ok && !m.baseline[m.key(te)] {
					at := m.fset.Position(te.Pos)
					if name, ok := m.rel(at.Filename); ok {
						seen[place{name, at.Line, te.Msg}] = true
					}
				}
			},
			Importer: importer(func(name string) (*types.Package, error) {
				if name == "unsafe" {
					return types.Unsafe, nil
				}
				dep := p.Imports[name]
				if dep == nil {
					return nil, fmt.Errorf("no package %q", name)
				}
				if t := fresh[dep]; t != nil {
					return t, nil
				}
				return dep.Types, nil
			}),
		}
		if p.Module != nil && p.Module.GoVersion != "" {
			conf.GoVersion = "go" + p.Module.GoVersion
		}
		fresh[p], _ = conf.Check(p.PkgPath, m.fset, files, nil)
	}
	for at := range seen {
		o.Breaks = append(o.Breaks, at)
	}
	sort.Slice(o.Breaks, func(i, j int) bool {
		a, b := o.Breaks[i], o.Breaks[j]
		return a.File < b.File || a.File == b.File && (a.Line < b.Line || a.Line == b.Line && a.Msg < b.Msg)
	})
	return o
}

type importer func(string) (*types.Package, error)

func (f importer) Import(path string) (*types.Package, error) { return f(path) }

// change returns the file with one edit made, on the line it stands on, or why it cannot be made.
func change(source string, e edit) (string, string) {
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "", source, parser.SkipObjectResolution)
	if err != nil {
		return "", err.Error()
	}
	var name *ast.Ident
	var sig *ast.FuncType
	var asked *ast.Field // a method of an interface
	ast.Inspect(file, func(n ast.Node) bool {
		at := func(id *ast.Ident) bool {
			return name == nil && id.Name == e.Name && fset.Position(id.Pos()).Line == e.Line
		}
		switch d := n.(type) {
		case *ast.FuncDecl:
			if at(d.Name) {
				name, sig = d.Name, d.Type
			}
		case *ast.TypeSpec:
			if at(d.Name) {
				name = d.Name
			}
		case *ast.Field:
			if f, ok := d.Type.(*ast.FuncType); ok && len(d.Names) == 1 && !f.Func.IsValid() && at(d.Names[0]) {
				name, sig, asked = d.Names[0], f, d
			}
		}
		return true
	})
	if name == nil {
		return "", "not found"
	}
	splice := func(from, to token.Pos, with string) string {
		return source[:fset.Position(from).Offset] + with + source[fset.Position(to).Offset:]
	}
	if e.Edit == "remove" && asked != nil {
		return splice(asked.Pos(), asked.End(), ""), ""
	}
	if e.Edit == "remove" {
		return splice(name.Pos(), name.End(), name.Name+"OracleGone"), ""
	}
	if sig == nil {
		return "", "not a function"
	}
	params := sig.Params.List
	if e.Edit == "param" {
		switch {
		case len(params) == 0:
			return splice(sig.Params.Opening+1, sig.Params.Opening+1, "_ "+newType), ""
		case len(params[0].Names) == 0:
			return splice(params[0].Pos(), params[0].Pos(), newType+", "), ""
		}
		return splice(params[0].Pos(), params[0].Pos(), "_ "+newType+", "), ""
	}
	var first ast.Expr
	if len(params) > 0 {
		first = params[0].Type
	} else if sig.Results != nil && len(sig.Results.List) > 0 {
		first = sig.Results.List[0].Type
	} else {
		return "", "no parameter and no result"
	}
	if v, ok := first.(*ast.Ellipsis); ok {
		first = v.Elt
	}
	if fset.Position(first.Pos()).Line != fset.Position(first.End()).Line {
		return "", "a type over several lines"
	}
	return splice(first.Pos(), first.End(), newType), ""
}
