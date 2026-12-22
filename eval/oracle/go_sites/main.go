// Command go_sites lists every call place of a Go module as the type checker binds it, one JSON row each, in the
// format eval/oracle/call_places.py reads: file, line, col, name, shape, targets [[file, line, name]] in the module,
// and why there is no target (outside, function value, parameter). Conversions are not calls.
//
//	go run . MODULE_ROOT > sites.jsonl    # test files included; files the build leaves out are listed on stderr
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"golang.org/x/tools/go/packages"
)

type row struct {
	File    string   `json:"file"`
	Line    int      `json:"line"`
	Col     int      `json:"col"`
	Name    string   `json:"name"`
	Shape   string   `json:"shape"`
	Targets [][3]any `json:"targets"`
	Why     string   `json:"why,omitempty"`
	Note    string   `json:"note,omitempty"`
}

type lister struct {
	root string
	fset *token.FileSet
	info *types.Info
	pkg  *types.Package
}

func (l *lister) rel(file string) (string, bool) {
	r, err := filepath.Rel(l.root, file)
	return filepath.ToSlash(r), err == nil && !strings.HasPrefix(r, "..")
}

// callee is the identifier that names what is called, or nil for a computed callee such as fs[i]().
func callee(e ast.Expr) *ast.Ident {
	switch e := ast.Unparen(e).(type) {
	case *ast.Ident:
		return e
	case *ast.SelectorExpr:
		return e.Sel
	case *ast.IndexExpr: // f[T]()
		return callee(e.X)
	case *ast.IndexListExpr:
		return callee(e.X)
	}
	return nil
}

func (l *lister) shape(e ast.Expr) string {
	switch e := ast.Unparen(e).(type) {
	case *ast.Ident:
		if o := l.info.Uses[e]; o != nil && o.Pkg() != nil && o.Pkg() != l.pkg && o.Parent() == o.Pkg().Scope() {
			return "f() dot import"
		}
		return "f()"
	case *ast.IndexExpr:
		return l.shape(e.X)
	case *ast.IndexListExpr:
		return l.shape(e.X)
	case *ast.SelectorExpr:
		switch on := ast.Unparen(e.X).(type) {
		case *ast.CallExpr:
			return "f().m()"
		case *ast.Ident:
			o := l.info.Uses[on]
			if _, ok := o.(*types.PkgName); ok {
				return "pkg.f()"
			}
			if o != nil && o.Pkg() != nil && o.Parent() == o.Pkg().Scope() {
				return "mod.m()"
			}
			return "x.m()"
		}
		return "a.b.m()"
	}
	return "computed()"
}

func (l *lister) place(c *ast.CallExpr) (row, bool) {
	if tv, ok := l.info.Types[c.Fun]; ok && tv.IsType() {
		return row{}, false // a conversion
	}
	id := callee(c.Fun)
	at := c.Lparen
	r := row{Shape: l.shape(c.Fun), Targets: [][3]any{}}
	if id != nil {
		at, r.Name = id.Pos(), id.Name
	}
	p := l.fset.Position(at)
	file, ok := l.rel(p.Filename)
	if !ok {
		return row{}, false
	}
	r.File, r.Line, r.Col = file, p.Line, p.Column-1
	if id == nil {
		r.Why = "computed callee"
		return r, true
	}
	switch o := l.info.Uses[id].(type) {
	case *types.Func:
		o = o.Origin()
		d := l.fset.Position(o.Pos())
		if f, ok := l.rel(d.Filename); ok && o.Pos().IsValid() {
			r.Targets = append(r.Targets, [3]any{f, d.Line, o.Name()})
		} else {
			r.Why = "outside"
		}
		if recv := o.Signature().Recv(); recv != nil && types.IsInterface(recv.Type()) {
			r.Note = "interface member"
		} else if sel := l.info.Selections[selector(c.Fun)]; sel != nil && len(sel.Index()) > 1 {
			r.Note = "embedded"
		}
	case *types.Builtin:
		r.Why = "outside"
	case *types.Var:
		switch {
		case o.IsField():
			r.Why = "function value: field"
		case o.Pkg() != nil && o.Parent() == o.Pkg().Scope():
			r.Why = "function value: package variable"
		default:
			r.Why = "function value: local or parameter"
		}
	default:
		r.Why = "unresolved"
	}
	return r, true
}

func selector(e ast.Expr) *ast.SelectorExpr {
	switch e := ast.Unparen(e).(type) {
	case *ast.SelectorExpr:
		return e
	case *ast.IndexExpr:
		return selector(e.X)
	case *ast.IndexListExpr:
		return selector(e.X)
	}
	return nil
}

func main() {
	root, err := filepath.EvalSymlinks(os.Args[1])
	if err == nil {
		root, err = filepath.Abs(root)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	fset := token.NewFileSet()
	mode := packages.NeedName | packages.NeedFiles | packages.NeedCompiledGoFiles | packages.NeedImports | packages.NeedDeps |
		packages.NeedTypes | packages.NeedSyntax | packages.NeedTypesInfo | packages.NeedModule
	pkgs, err := packages.Load(&packages.Config{Mode: mode, Dir: root, Fset: fset, Tests: true}, "./...")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	seen, rows, errs, ignored := map[string]bool{}, []row{}, 0, map[string]bool{}
	for _, p := range pkgs {
		for _, e := range p.Errors {
			errs++
			fmt.Fprintln(os.Stderr, "error:", e)
		}
		for _, f := range p.IgnoredFiles {
			if r, ok := (&lister{root: root}).rel(f); ok {
				ignored[r] = true
			}
		}
		l := &lister{root, fset, p.TypesInfo, p.Types}
		for _, f := range p.Syntax {
			ast.Inspect(f, func(n ast.Node) bool {
				if c, ok := n.(*ast.CallExpr); ok {
					if r, ok := l.place(c); ok {
						if k := fmt.Sprint(r.File, ":", r.Line, ":", r.Col); !seen[k] { // a test variant repeats its package
							seen[k] = true
							rows = append(rows, r)
						}
					}
				}
				return true
			})
		}
	}
	sort.Slice(rows, func(i, j int) bool {
		a, b := rows[i], rows[j]
		if a.File != b.File {
			return a.File < b.File
		}
		return a.Line < b.Line || a.Line == b.Line && a.Col < b.Col
	})
	w := bufio.NewWriter(os.Stdout)
	defer w.Flush()
	enc := json.NewEncoder(w)
	for _, r := range rows {
		if err := enc.Encode(r); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(2)
		}
	}
	left := make([]string, 0, len(ignored))
	for f := range ignored {
		left = append(left, f)
	}
	sort.Strings(left)
	fmt.Fprintf(os.Stderr, "packages=%d errors=%d places=%d files_left_out=%v\n", len(pkgs), errs, len(rows), left)
}
