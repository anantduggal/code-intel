#!/usr/bin/env node
// ts_calls_oracle.mjs: compiler-based ground-truth call edges for a TS/JS repo.
//
// usage:
//   node ts_calls_oracle.mjs <repo_dir> [--tsconfig path]... --out edges.tsv
//        [--typescript <path to typescript pkg dir>] [--no-workspace] [--caller-mode nearest|top] [--sites sites.jsonl]
//
// Needs the JS compiler API: typescript 5.x or 6.x (NOT typescript@7, the Go port, which ships no typescript.js).
// Lookup order: --typescript, $TS_ORACLE_TYPESCRIPT, $TMPDIR/tsgo-node/node_modules/typescript, `typescript`.
// (It never loads typescript from the analysed repo: that would run repo code.)
//
// Programs: one ts.createProgram per --tsconfig (solution-style configs with `files: []` are expanded through
// their `references`). With no --tsconfig: one in-memory program over all .ts/.tsx/.mts/.cts/.js/.jsx/.mjs/.cjs files
// (allowJs, jsx preserve, skipLibCheck, noEmit, bundler resolution) excluding node_modules/dist/build/....
// Workspace packages (any package.json with a "name" under repo_dir, outside node_modules) are added to `paths`
// (existing `paths` keys win) so cross-package imports resolve to source without `npm install`. --no-workspace disables.
//
// ONE walk of every root source file of every program (skipping .d.ts and node_modules). Sites:
//   call       CallExpression (incl. optional calls, super(...), fn.call(...)/fn.apply(...) -> fn)
//   new        NewExpression (callee = the class; explicit constructors are mapped to their class)
//   jsx        JsxOpeningElement / JsxSelfClosingElement tag
//   decorator  Decorator (`@dec` or `@dec(...)`: callee = dec)
//   tagged     TaggedTemplateExpression tag
//   extends    class `extends X` heritage expression (callee = X)
//   get        property access that resolves to a get accessor (not a call syntactically, but runs code)
//   ref        identifier / property name that resolves to a function, method, function-valued const, or class,
//              used as a VALUE but not called here (arr.map(fn), onClick={handler}, memo(Foo), {handler}, fn.bind(x))
//   iface      a call whose callee resolves to an interface/type-literal member or an abstract method
//   impl       for each iface edge: (a) class members with the same name in classes that (transitively)
//              `implements` / `extends` the declaring type (heritage CHA); (b) members of object literals whose
//              contextual type is the declaring type (`const api: Api = { m }`, `f(): Api { return { m } }`);
//              (c) `const m: Api['m'] = ...`. Structural conformance without any annotation is NOT found.
//              impl is an over-approximation (like CHA): score it separately.
// Callee resolution: checker.getSymbolAtLocation(name node), aliases followed with getAliasedSymbol (imports,
// re-exports, barrels, `export default`), shorthand `{f}` via getShorthandAssignmentValueSymbol, `const f = g` followed
// one hop (up to 3), `const { f } = x` to the member f of x, overloads collapsed to the implementation; fallback
// getResolvedSignature(site).declaration.
// Only declarations in repo_dir, outside node_modules, not .d.ts are kept.
// Caller: nearest enclosing FunctionDeclaration / MethodDeclaration / Constructor ("Class.constructor") /
// Get/SetAccessor / function or arrow or class expression assigned to a const/let/var, class property, object
// property, `export default`, or `a.b = ...`. Anonymous callbacks are attributed to the next enclosing named one.
// A function expression passed to a call that initialises a MODULE-LEVEL variable (const Foo = memo(() => ...))
// is named after that variable. Class-body code that is not inside a member function (property initialisers,
// decorators, extends) is attributed to the class. Otherwise caller = "<module>" with caller_line 0.
// --caller-mode top: attribute to the OUTERMOST named caller instead (for indexers that only keep top-level fns).
// --caller-mode tsserver: mimic tsserver's call-hierarchy caller rules (constructor -> class; only const / class-property
// function initialisers and named function expressions are callers; object-property arrows are not), for diffing.
//
// Output TSV header:
//   caller_file caller_name caller_line callee_file callee_name callee_line kind site_line
// Paths relative to repo_dir ('/' separators). Lines 1-based (line of the declaration's name node).
// Names: methods "Class.method", object-literal members "obj.member", default exports the declared name or "default".
// Runtime and counts by kind go to stderr.
//
// --sites writes EVERY call place too (call / new / jsx / decorator / tagged), resolved or not, one JSON row each, as
// eval/oracle/call_places.py reads them: file, line, col, name, shape, targets [[file, line, name]] in the repo, and
// why there is no target: outside (a dependency, the standard library, an ambient declaration), parameter (a value
// passed in), function value: local (a variable inside a function whose value is computed, `const f = vi.fn()`), anonymous (a function without a name), unresolved (the checker names no declaration).
// Where the function is in a package, `package` names the one that declares it (`@types/node` for Node's own modules);
// it is '' for TypeScript's own library.

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const T0 = performance.now();

function die(msg) {
  process.stderr.write(`ts_calls_oracle: ${msg}\n` +
    'usage: node ts_calls_oracle.mjs <repo_dir> [--tsconfig path]... --out edges.tsv ' +
    '[--typescript dir] [--no-workspace] [--caller-mode nearest|top]\n');
  process.exit(2);
}

// ---------- args ----------
const argv = process.argv.slice(2);
let repoArg, outArg, sitesArg, tsArg, workspace = true, callerMode = 'nearest';
const tsconfigArgs = [];
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a === '--tsconfig') tsconfigArgs.push(argv[++i]);
  else if (a === '--out') outArg = argv[++i];
  else if (a === '--sites') sitesArg = argv[++i];
  else if (a === '--typescript') tsArg = argv[++i];
  else if (a === '--no-workspace') workspace = false;
  else if (a === '--caller-mode') callerMode = argv[++i];
  else if (a.startsWith('--')) die(`unknown flag ${a}`);
  else if (!repoArg) repoArg = a;
  else die(`unexpected argument ${a}`);
}
if (!repoArg) die('missing <repo_dir>');
if (!outArg) die('missing --out');
if (!['nearest', 'top', 'tsserver'].includes(callerMode)) die('--caller-mode must be nearest, top or tsserver');
const REPO = fs.realpathSync(path.resolve(repoArg));

// ---------- load typescript ----------
const require = createRequire(import.meta.url);
let ts;
{
  const cands = [tsArg, process.env.TS_ORACLE_TYPESCRIPT,
    process.env.TMPDIR && path.join(process.env.TMPDIR, 'tsgo-node/node_modules/typescript'), 'typescript'].filter(Boolean);
  const tried = [];
  for (const c of cands) {
    try {
      const m = require(c);
      if (m && typeof m.createProgram === 'function') { ts = m; break; }
      tried.push(`${c} (no createProgram: typescript@7?)`);
    } catch (e) { tried.push(`${c} (${e.code || e.message})`); }
  }
  if (!ts) die(`cannot load typescript 5.x/6.x JS API; tried: ${tried.join('; ')}`);
}
const SK = ts.SyntaxKind;
process.stderr.write(`typescript ${ts.version}; repo ${REPO}\n`);

// ---------- file helpers ----------
const EXCLUDED_DIRS = new Set(['node_modules', 'dist', 'build', '.git', 'coverage', 'out', '.next', '.turbo',
  '.cache', '.output', '.svelte-kit', '.nuxt', 'vendor']);
const SRC_RE = /\.(?:[cm]?[jt]sx?)$/;
const DTS_RE = /\.d\.[cm]?ts$|\.d\.[^/]*\.ts$/;
const realCache = new Map();
function real(f) {
  let r = realCache.get(f);
  if (r === undefined) { try { r = fs.realpathSync(f); } catch { r = f; } realCache.set(f, r); }
  return r;
}
function relOf(f) { return path.relative(REPO, real(f)).split(path.sep).join('/'); }
function isOwnFile(f) {
  if (DTS_RE.test(f)) return false;
  const rel = path.relative(REPO, real(f));
  if (!rel || rel.startsWith('..') || path.isAbsolute(rel)) return false;
  return !rel.split(path.sep).includes('node_modules');
}
function walkDir(dir, onFile, depth = 0) {
  let ents;
  try { ents = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
  for (const e of ents) {
    if (e.isDirectory()) {
      if (EXCLUDED_DIRS.has(e.name) || e.name.startsWith('.')) continue;
      walkDir(path.join(dir, e.name), onFile, depth + 1);
    } else if (e.isFile()) onFile(path.join(dir, e.name), depth);
  }
}

// ---------- workspace packages -> paths ----------
function workspacePaths() {
  const paths = {};
  walkDir(REPO, (f) => {
    if (path.basename(f) !== 'package.json') return;
    let pkg;
    try { pkg = JSON.parse(fs.readFileSync(f, 'utf8')); } catch { return; }
    if (!pkg || typeof pkg.name !== 'string' || !pkg.name) return;
    const dir = path.dirname(f);
    const jsToTs = (p) => typeof p === 'string'
      ? [p, p.replace(/^\.\/(dist|build|lib|out)\//, './src/').replace(/\.(c|m)?js$/, '.ts'),
        p.replace(/^\.\/(dist|build|lib|out)\//, './src/').replace(/\.(c|m)?js$/, '.tsx')] : [];
    const cands = [...jsToTs(pkg.source), 'src/index.ts', 'src/index.tsx', 'src/index.mts', 'src/index.js',
      'index.ts', 'index.tsx', 'src/main.ts', ...jsToTs(pkg.module), ...jsToTs(pkg.main)];
    const entry = cands.map((c) => path.join(dir, c)).find((p) => !DTS_RE.test(p) && fs.existsSync(p) && fs.statSync(p).isFile());
    if (entry && !paths[pkg.name]) {
      paths[pkg.name] = [entry];
      paths[`${pkg.name}/*`] = [path.join(dir, 'src', '*'), path.join(dir, '*')];
    }
  });
  return paths;
}

// ---------- program configs ----------
function parseTsconfig(p, seen = new Set()) {
  let abs = path.resolve(p);
  if (!fs.existsSync(abs)) abs = path.resolve(REPO, p);
  if (fs.existsSync(abs) && fs.statSync(abs).isDirectory()) abs = path.join(abs, 'tsconfig.json');
  if (seen.has(abs)) return [];
  seen.add(abs);
  const read = ts.readConfigFile(abs, ts.sys.readFile);
  if (read.error) die(`cannot read ${abs}: ${ts.flattenDiagnosticMessageText(read.error.messageText, ' ')}`);
  const parsed = ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(abs), undefined, abs);
  const out = [];
  if (parsed.fileNames.length) {
    out.push({ name: path.relative(REPO, abs) || abs, rootNames: parsed.fileNames, options: parsed.options,
      projectReferences: parsed.projectReferences, errors: parsed.errors.length });
  }
  for (const ref of parsed.projectReferences || []) out.push(...parseTsconfig(ref.path, seen));
  return out;
}
function defaultConfig() {
  const rootNames = [];
  walkDir(REPO, (f) => { if (SRC_RE.test(f) && !DTS_RE.test(f)) rootNames.push(f); });
  return {
    name: '<in-memory>', rootNames, errors: 0,
    options: {
      allowJs: true, checkJs: false, jsx: ts.JsxEmit.Preserve, noEmit: true, skipLibCheck: true,
      target: ts.ScriptTarget.ESNext, module: ts.ModuleKind.ESNext, moduleResolution: ts.ModuleResolutionKind.Bundler,
      resolveJsonModule: true, esModuleInterop: true, allowSyntheticDefaultImports: true,
      allowImportingTsExtensions: true, maxNodeModuleJsDepth: 0, strict: false,
    },
  };
}
const configs = tsconfigArgs.length ? tsconfigArgs.flatMap((p) => parseTsconfig(p)) : [defaultConfig()];
const wsPaths = workspace ? workspacePaths() : {};

// ---------- output state ----------
const edges = new Set();
const rows = [];
const kindCounts = {};
const places = []; // --sites
const stats = { sites: 0, resolved_sites: 0, no_symbol: 0, external_or_dts: 0, non_function_target: 0,
  param_or_binding: 0, anonymous_target: 0, var_alias_followed: 0, impl_lookups: 0, structural_impls: 0 };
const walkedFiles = new Set();

function lineOf(node) {
  const sf = node.getSourceFile();
  return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
}
function skipOuter(e) {
  while (e && (ts.isParenthesizedExpression(e) || ts.isAsExpression(e) || ts.isNonNullExpression(e) ||
    ts.isTypeAssertionExpression(e) || (ts.isSatisfiesExpression && ts.isSatisfiesExpression(e)) ||
    ts.isPartiallyEmittedExpression(e))) e = e.expression;
  return e;
}
function propNameText(n) {
  if (!n) return undefined;
  if (ts.isIdentifier(n) || ts.isPrivateIdentifier(n) || ts.isStringLiteralLike(n) || ts.isNumericLiteral(n)) return n.text;
  if (ts.isComputedPropertyName(n)) {
    const e = skipOuter(n.expression);
    if (ts.isStringLiteralLike(e) || ts.isNumericLiteral(e)) return e.text;
    return `[${n.expression.getText()}]`;
  }
  return n.getText();
}
function hasMod(node, kind) { return !!(ts.canHaveModifiers(node) && ts.getModifiers(node)?.some((m) => m.kind === kind)); }
function defaultKw(node) { return ts.canHaveModifiers(node) && ts.getModifiers(node)?.find((m) => m.kind === SK.DefaultKeyword); }
function isFnExpr(e) { e = skipOuter(e); return !!e && (ts.isArrowFunction(e) || ts.isFunctionExpression(e)); }
function isFnOrClassExpr(e) { e = skipOuter(e); return !!e && (isFnExpr(e) || ts.isClassExpression(e)); }

// Name a function/class expression from where it is assigned (through outer expressions). Returns
// {name, nameNode} or undefined. allowHoc: also accept `const X = hoc(() => ...)` at module level.
function assignedName(expr, allowHoc) {
  let cur = expr, p = expr.parent;
  while (p && (ts.isParenthesizedExpression(p) || ts.isAsExpression(p) || ts.isNonNullExpression(p) ||
    ts.isTypeAssertionExpression(p) || (ts.isSatisfiesExpression && ts.isSatisfiesExpression(p)))) { cur = p; p = p.parent; }
  if (!p) return undefined;
  if (ts.isVariableDeclaration(p) && p.initializer === cur && ts.isIdentifier(p.name)) return { name: p.name.text, nameNode: p.name, decl: p };
  if ((ts.isPropertyDeclaration(p) || ts.isPropertyAssignment(p)) && p.initializer === cur) {
    return { name: `${ownerName(p)}.${propNameText(p.name)}`, nameNode: p.name, decl: p };
  }
  if (ts.isExportAssignment(p)) return { name: 'default', nameNode: p, decl: p };
  if (ts.isBinaryExpression(p) && p.right === cur && p.operatorToken.kind === SK.EqualsToken) {
    const l = p.left;
    if (ts.isIdentifier(l)) return { name: l.text, nameNode: l, decl: p };
    if (ts.isPropertyAccessExpression(l)) return { name: accessPath(l), nameNode: l.name, decl: p };
  }
  if (allowHoc && ts.isCallExpression(p) && p.arguments.includes(cur)) {
    // walk up nested hoc calls: const X = a(b(() => ...))
    let call = p;
    while (call.parent && ts.isCallExpression(call.parent) && call.parent.arguments.includes(call)) call = call.parent;
    let q = call.parent, c2 = call;
    while (q && (ts.isParenthesizedExpression(q) || ts.isAsExpression(q) || (ts.isSatisfiesExpression && ts.isSatisfiesExpression(q)))) { c2 = q; q = q.parent; }
    if (q && ts.isVariableDeclaration(q) && q.initializer === c2 && ts.isIdentifier(q.name) &&
      ts.isVariableDeclarationList(q.parent) && ts.isVariableStatement(q.parent.parent) && ts.isSourceFile(q.parent.parent.parent)) {
      return { name: q.name.text, nameNode: q.name, decl: q };
    }
  }
  return undefined;
}
// a.b.c for property-access chains, skipping (x as T), x!, (x); drops a leading module.exports./exports.
function accessPath(e) {
  const parts = [];
  e = skipOuter(e);
  while (e && ts.isPropertyAccessExpression(e)) { parts.unshift(e.name.text); e = skipOuter(e.expression); }
  if (e && ts.isIdentifier(e)) parts.unshift(e.text);
  else if (e && e.kind === SK.ThisKeyword) parts.unshift('this');
  else parts.unshift('<expr>');
  let s = parts.join('.');
  s = s.replace(/^(module\.)?exports\./, '');
  return s;
}
function ownerName(member) {
  const o = member.parent;
  if (!o) return '<anon>';
  if (ts.isClassDeclaration(o) || ts.isInterfaceDeclaration(o)) return o.name ? o.name.text : 'default';
  if (ts.isClassExpression(o)) return o.name ? o.name.text : (assignedName(o, true)?.name ?? '<class>');
  if (ts.isObjectLiteralExpression(o)) return assignedName(o, false)?.name ?? '<obj>';
  if (ts.isTypeLiteralNode(o)) {
    const ta = o.parent;
    if (ta && ts.isTypeAliasDeclaration(ta)) return ta.name.text;
    if (ta && (ts.isPropertySignature(ta) || ts.isPropertyDeclaration(ta))) return `${ownerName(ta)}.${propNameText(ta.name)}`;
    return '<type>';
  }
  return '<anon>';
}

// ---------- per program ----------
for (const cfg of configs) {
  const tP = performance.now();
  const options = { ...cfg.options, noEmit: true, skipLibCheck: true };
  delete options.declaration; delete options.composite; delete options.incremental; delete options.tsBuildInfoFile;
  delete options.emitDeclarationOnly; delete options.outDir; delete options.isolatedDeclarations;
  if (workspace) options.paths = { ...wsPaths, ...(options.paths || {}) };
  const program = ts.createProgram({ rootNames: cfg.rootNames, options, projectReferences: cfg.projectReferences });
  const checker = program.getTypeChecker();
  const tProg = performance.now() - tP;
  const roots = new Set(cfg.rootNames.map((f) => path.resolve(f)));
  const ownSfs = program.getSourceFiles().filter((sf) => roots.has(path.resolve(sf.fileName)) && isOwnFile(sf.fileName));
  const allOwnSfs = program.getSourceFiles().filter((sf) => isOwnFile(sf.fileName));

  // ----- heritage index (for iface -> impl) built lazily -----
  let subtypes; // Map<baseDecl, Set<subDecl(class|interface)>>
  function buildHeritage() {
    subtypes = new Map();
    const add = (base, sub) => { let s = subtypes.get(base); if (!s) subtypes.set(base, (s = new Set())); s.add(sub); };
    const visitH = (n) => {
      if ((ts.isClassLike(n) || ts.isInterfaceDeclaration(n)) && n.heritageClauses) {
        for (const hc of n.heritageClauses) for (const t of hc.types) {
          let s;
          try { s = checker.getSymbolAtLocation(ts.isPropertyAccessExpression(t.expression) ? t.expression.name : t.expression); } catch { s = undefined; }
          s = skipAlias(s);
          for (const d of s?.declarations || []) add(d, n);
        }
      }
      ts.forEachChild(n, visitH);
    };
    for (const sf of allOwnSfs) visitH(sf);
    // structural implementations: object literals whose contextual type is a declared interface / type alias
    // (const api: StoreApi<T> = { getState, setState }). One getContextualType per object literal, done once.
    objImpls = new Map();
    typedMemberImpls = new Map();
    const ownersOfType = (t, acc) => {
      if (!t) return acc;
      if (t.isUnionOrIntersection && t.isUnionOrIntersection()) { for (const u of t.types) ownersOfType(u, acc); return acc; }
      for (const d of t.aliasSymbol?.declarations || []) acc.add(d);
      for (const d of t.symbol?.declarations || []) {
        if (ts.isTypeLiteralNode(d) && d.parent && ts.isTypeAliasDeclaration(d.parent)) acc.add(d.parent);
        else if (ts.isInterfaceDeclaration(d) || ts.isTypeLiteralNode(d) || ts.isClassLike(d)) acc.add(d);
      }
      return acc;
    };
    const visitO = (n) => {
      // `const getState: StoreApi<T>['getState'] = () => ...` declares an implementation of StoreApi.getState
      if ((ts.isVariableDeclaration(n) || ts.isPropertyDeclaration(n)) && n.type && ts.isIndexedAccessTypeNode(n.type) &&
        ts.isTypeReferenceNode(n.type.objectType) && ts.isLiteralTypeNode(n.type.indexType) &&
        ts.isStringLiteral(n.type.indexType.literal) && n.initializer) {
        let sy;
        try { sy = checker.getSymbolAtLocation(ts.isQualifiedName(n.type.objectType.typeName) ? n.type.objectType.typeName.right : n.type.objectType.typeName); } catch { sy = undefined; }
        for (const o of skipAlias(sy)?.declarations || []) {
          let m = typedMemberImpls.get(o); if (!m) typedMemberImpls.set(o, (m = new Map()));
          const k = n.type.indexType.literal.text;
          let l = m.get(k); if (!l) m.set(k, (l = [])); l.push(n);
        }
      }
      if (ts.isObjectLiteralExpression(n)) {
        let t;
        try { t = checker.getContextualType(n); } catch { t = undefined; }
        for (const o of ownersOfType(t, new Set())) {
          let l = objImpls.get(o); if (!l) objImpls.set(o, (l = [])); l.push(n);
        }
      }
      ts.forEachChild(n, visitO);
    };
    for (const sf of allOwnSfs) visitO(sf);
  }
  let objImpls, typedMemberImpls;
  function implsOf(memberDecl) {
    stats.impl_lookups++;
    if (!subtypes) buildHeritage();
    let owner = memberDecl.parent;
    if (owner && ts.isTypeLiteralNode(owner) && owner.parent && ts.isTypeAliasDeclaration(owner.parent)) owner = owner.parent;
    const name = propNameText(memberDecl.name);
    const out = [];
    const seen = new Set([owner]);
    const queue = [owner];
    while (queue.length) {
      const t = queue.shift();
      for (const sub of subtypes.get(t) || []) {
        if (seen.has(sub)) continue;
        seen.add(sub); queue.push(sub);
        if (!ts.isClassLike(sub)) continue;
        for (const m of sub.members) {
          if (!m.name || propNameText(m.name) !== name) continue;
          if (ts.isMethodDeclaration(m) && !m.body) continue;
          if (ts.isMethodDeclaration(m) || ts.isGetAccessorDeclaration(m) || ts.isSetAccessorDeclaration(m) ||
            (ts.isPropertyDeclaration(m) && m.initializer)) out.push(m);
        }
      }
    }
    for (const o of seen) {
      for (const d of typedMemberImpls.get(o)?.get(name) || []) { out.push(d); stats.structural_impls++; }
      for (const obj of objImpls.get(o) || []) {
        for (const pr of obj.properties) {
          if (!pr.name || propNameText(pr.name) !== name) continue;
          if (ts.isShorthandPropertyAssignment(pr)) {
            const v = checker.getShorthandAssignmentValueSymbol(pr);
            for (const d of v ? declsOfSymbol(v) : []) { out.push(d); stats.structural_impls++; }
          } else if (ts.isPropertyAssignment(pr) && !isFnOrClassExpr(pr.initializer) &&
            (ts.isIdentifier(skipOuter(pr.initializer)) || ts.isPropertyAccessExpression(skipOuter(pr.initializer)))) {
            const init = skipOuter(pr.initializer);
            let sy; try { sy = checker.getSymbolAtLocation(ts.isPropertyAccessExpression(init) ? init.name : init); } catch { sy = undefined; }
            for (const d of sy ? declsOfSymbol(sy) : []) { out.push(d); stats.structural_impls++; }
          } else if (ts.isMethodDeclaration(pr) || ts.isPropertyAssignment(pr) || ts.isGetAccessorDeclaration(pr)) {
            out.push(pr); stats.structural_impls++;
          }
        }
      }
    }
    return out;
  }

  function skipAlias(sym) {
    let n = 0;
    while (sym && (sym.flags & ts.SymbolFlags.Alias) && n++ < 25) {
      let a;
      try { a = checker.getAliasedSymbol(sym); } catch { a = undefined; }
      if (!a || a === sym) break;
      sym = a;
    }
    return sym;
  }

  // what `g` or `x.g` names, where a value is no more than that
  function symbolRead(value) {
    const read = skipOuter(value);
    if (!ts.isIdentifier(read) && !ts.isPropertyAccessExpression(read)) return undefined;
    try { return checker.getSymbolAtLocation(ts.isPropertyAccessExpression(read) ? read.name : read); } catch { return undefined; }
  }

  // the member of x that `{ f }` or `{ f: g }` takes out of it
  function memberTakenOut(binding) {
    const name = propNameText(binding.propertyName ?? binding.name);
    try { return checker.getTypeAtLocation(binding.parent).getProperty(name); } catch { return undefined; }
  }

  // symbol -> declaration nodes (value side), following shorthand, const-alias and destructuring hops; collapses overloads.
  function declsOfSymbol(sym, depth = 0) {
    sym = skipAlias(sym);
    if (!sym || !sym.declarations || !sym.declarations.length) return [];
    let decls = [];
    for (const d of sym.declarations) {
      if (ts.isShorthandPropertyAssignment(d)) {
        const v = checker.getShorthandAssignmentValueSymbol(d);
        if (v && depth < 3) { decls.push(...declsOfSymbol(v, depth + 1)); continue; }
      }
      if (ts.isVariableDeclaration(d) && d.initializer && depth < 3) {
        const s2 = symbolRead(d.initializer);
        const followed = s2 ? declsOfSymbol(s2, depth + 1).filter((x) => isFunctionish(x)) : [];
        if (followed.length) { stats.var_alias_followed++; decls.push(...followed); continue; }
      }
      if (ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent) && !d.dotDotDotToken && depth < 3) {
        // `const { f } = x; f()` calls what `x.f()` calls, `const { f = g } = x` that or g
        const [member, instead] = [memberTakenOut(d), d.initializer && symbolRead(d.initializer)];
        const followed = [member, instead].flatMap((s) => (s ? declsOfSymbol(s, depth + 1) : []));
        if (followed.length) { decls.push(...followed); continue; }
        if (!ts.findAncestor(d, ts.isParameter)) continue; // x is no value passed in: the type of x does not tell
      }
      if (ts.isInterfaceDeclaration(d) || ts.isTypeAliasDeclaration(d) || ts.isModuleDeclaration(d) ||
        ts.isEnumDeclaration(d) || ts.isTypeParameterDeclaration(d) || ts.isImportSpecifier(d) || ts.isImportClause(d) ||
        ts.isNamespaceImport(d) || ts.isImportEqualsDeclaration(d) || ts.isExportSpecifier(d) || ts.isSourceFile(d)) continue;
      decls.push(d);
    }
    // overloads: keep implementations when present
    const withBody = decls.filter((d) => (ts.isFunctionDeclaration(d) || ts.isMethodDeclaration(d) || ts.isConstructorDeclaration(d)) && d.body);
    if (withBody.length) {
      decls = decls.filter((d) => !((ts.isFunctionDeclaration(d) || ts.isMethodDeclaration(d) || ts.isConstructorDeclaration(d)) && !d.body) ||
        !withBody.some((b) => b.kind === d.kind && b.parent === d.parent));
    }
    return [...new Set(decls)];
  }

  function isFunctionish(d) {
    if (ts.isFunctionDeclaration(d) || ts.isMethodDeclaration(d) || ts.isMethodSignature(d) || ts.isConstructorDeclaration(d) ||
      ts.isGetAccessorDeclaration(d) || ts.isSetAccessorDeclaration(d) || ts.isClassDeclaration(d) || ts.isClassExpression(d) ||
      ts.isFunctionExpression(d) || ts.isArrowFunction(d)) return true;
    if ((ts.isVariableDeclaration(d) || ts.isPropertyDeclaration(d) || ts.isPropertyAssignment(d)) && d.initializer && isFnOrClassExpr(d.initializer)) return true;
    if (ts.isExportAssignment(d) && isFnOrClassExpr(d.expression)) return true;
    return false;
  }
  // value with call/construct signatures (e.g. const useStore = create(...)): checked by type, used for kind=ref.
  function hasCallableType(d) {
    // bounded cost: only module-level variables (const useStore = create(...)), not every local
    const stmt = d.parent && d.parent.parent;
    if (!stmt || !ts.isVariableStatement(stmt) || !ts.isSourceFile(stmt.parent)) return false;
    try {
      const t = checker.getTypeAtLocation(d.name ?? d);
      return t.getCallSignatures().length > 0 || t.getConstructSignatures().length > 0;
    } catch { return false; }
  }

  const entityCache = new Map();
  // declaration -> {file,name,line,iface,fnish} | null
  function entity(d) {
    if (entityCache.has(d)) return entityCache.get(d);
    let e = null;
    const sf = d.getSourceFile();
    // not in repo, in node_modules, a .d.ts, or an ambient `declare` (no code runs there)
    if (!isOwnFile(sf.fileName) || (d.flags & ts.NodeFlags.Ambient)) { entityCache.set(d, 'external'); return 'external'; }
    let name, nameNode, iface = false;
    switch (d.kind) {
      case SK.FunctionDeclaration:
        name = d.name ? d.name.text : 'default'; nameNode = d.name ?? defaultKw(d) ?? d; break;
      case SK.ClassDeclaration:
        name = d.name ? d.name.text : 'default'; nameNode = d.name ?? defaultKw(d) ?? d; break;
      case SK.Constructor:
        e = entity(d.parent); entityCache.set(d, e); return e;
      case SK.MethodDeclaration: case SK.GetAccessor: case SK.SetAccessor: case SK.PropertyDeclaration:
      case SK.PropertyAssignment: case SK.MethodSignature: case SK.PropertySignature:
        name = `${ownerName(d)}.${propNameText(d.name)}`; nameNode = d.name;
        iface = ts.isMethodSignature(d) || ts.isPropertySignature(d) || hasMod(d, SK.AbstractKeyword);
        break;
      case SK.VariableDeclaration:
        if (ts.isIdentifier(d.name)) { name = d.name.text; nameNode = d.name; }
        break;
      case SK.ExportAssignment:
        name = 'default'; nameNode = d; break;
      case SK.FunctionExpression: case SK.ArrowFunction: case SK.ClassExpression: {
        const a = assignedName(d, true);
        if (a) { name = a.name; nameNode = a.nameNode; break; }
        if (d.name) { name = d.name.text; nameNode = d.name; }
        break;
      }
      case SK.BinaryExpression: // JS assignment declarations: exports.f = ..., A.prototype.m = ..., this.x = ...
        if (ts.isPropertyAccessExpression(d.left)) { name = accessPath(d.left); nameNode = d.left.name; }
        else if (ts.isIdentifier(d.left)) { name = d.left.text; nameNode = d.left; }
        break;
      case SK.PropertyAccessExpression:
        name = accessPath(d); nameNode = d.name; break;
      case SK.Parameter: case SK.BindingElement:
        entityCache.set(d, 'param'); return 'param';
      default:
        break;
    }
    if (name !== undefined) e = { file: relOf(sf.fileName), name, line: lineOf(nameNode), iface, fnish: isFunctionish(d), decl: d };
    entityCache.set(d, e);
    return e;
  }

  // ----- caller resolution -----
  const callerCache = new Map();
  const MODULE = (sf) => ({ file: relOf(sf.fileName), name: '<module>', line: 0 });
  function namedCallerOf(n) {
    // returns caller entity if n is a named function-like/class container, else undefined
    switch (n.kind) {
      case SK.FunctionDeclaration:
        return { file: relOf(n.getSourceFile().fileName), name: n.name ? n.name.text : 'default', line: lineOf(n.name ?? defaultKw(n) ?? n) };
      case SK.MethodDeclaration: case SK.GetAccessor: case SK.SetAccessor:
        return { file: relOf(n.getSourceFile().fileName), name: `${ownerName(n)}.${propNameText(n.name)}`, line: lineOf(n.name) };
      case SK.Constructor:
        if (callerMode === 'tsserver') return undefined; // tsserver attributes constructor bodies to the class
        return { file: relOf(n.getSourceFile().fileName), name: `${ownerName(n)}.constructor`, line: lineOf(n.getFirstToken() ?? n) };
      case SK.ArrowFunction: case SK.FunctionExpression: case SK.ClassExpression: {
        if (callerMode === 'tsserver') {
          // tsserver isAssignedExpression: initializer of a `const` or of a class property (identifier name); or named
          const p = n.parent;
          if (p && ((ts.isVariableDeclaration(p) && (ts.getCombinedNodeFlags(p) & ts.NodeFlags.Const)) || ts.isPropertyDeclaration(p)) &&
            p.initializer === n && ts.isIdentifier(p.name)) {
            return { file: relOf(n.getSourceFile().fileName), name: ts.isPropertyDeclaration(p) ? `${ownerName(p)}.${p.name.text}` : p.name.text,
              line: lineOf(p.name), isClass: ts.isClassExpression(n) };
          }
          if (n.name) return { file: relOf(n.getSourceFile().fileName), name: n.name.text, line: lineOf(n.name), isClass: ts.isClassExpression(n) };
          return undefined;
        }
        const a = assignedName(n, true);
        if (a) return { file: relOf(n.getSourceFile().fileName), name: a.name, line: lineOf(a.nameNode) };
        if (n.name && !ts.isClassExpression(n)) return { file: relOf(n.getSourceFile().fileName), name: n.name.text, line: lineOf(n.name) };
        return undefined;
      }
      case SK.ClassDeclaration:
        return { file: relOf(n.getSourceFile().fileName), name: n.name ? n.name.text : 'default', line: lineOf(n.name ?? defaultKw(n) ?? n), isClass: true };
      default:
        return undefined;
    }
  }
  function callerOf(site) {
    let start = site.parent;
    // decorators (and their arguments) run at class-definition time: attribute to the class, not the member
    const dec = ts.findAncestor(site, (n) => ts.isDecorator(n) || ((ts.isFunctionLike(n) || ts.isClassLike(n)) && n !== site && !!namedCallerOf(n)));
    if (dec && ts.isDecorator(dec)) start = ts.findAncestor(dec, ts.isClassLike) ?? dec.parent;
    const chain = [];
    for (let n = start; n; n = n.parent) {
      if (ts.isSourceFile(n)) break;
      const c = namedCallerOf(n);
      if (c) {
        if (ts.isClassExpression(n)) c.isClass = true;
        chain.push(c);
        if (callerMode !== 'top') break;
      }
    }
    if (!chain.length) return MODULE(site.getSourceFile());
    if (callerMode !== 'top') return chain[0];
    const fns = chain.filter((c) => !c.isClass);
    // top: outermost function-like, but class members stay "Class.method"
    if (!fns.length) return chain[chain.length - 1];
    const outer = fns[fns.length - 1];
    return outer;
  }

  function emit(site, target, kind, siteNode) {
    const caller = callerOf(site);
    const key = `${caller.file}\t${caller.name}\t${caller.line}\t${target.file}\t${target.name}\t${target.line}\t${kind}\t${lineOf(siteNode)}`;
    if (edges.has(key)) return;
    edges.add(key);
    rows.push(key);
    kindCounts[kind] = (kindCounts[kind] || 0) + 1;
  }

  // ----- every call place (--sites) -----
  // How the callee is written: `f()`, `ns.f()` (namespace import), `mod.m()` (an object made at module level),
  // `this.m()`, `f().m()` (a call on a returned object), `x.m()`, or the kind for new / jsx / decorator / tagged.
  function shapeOf(site, kind) {
    if (kind !== 'call') return kind;
    const callee = skipOuter(site.expression);
    if (callee.kind === SK.SuperKeyword) return 'super()';
    if (ts.isIdentifier(callee)) return 'f()';
    if (!ts.isPropertyAccessExpression(callee) && !ts.isElementAccessExpression(callee)) return 'computed()';
    const on = skipOuter(callee.expression);
    if (on.kind === SK.ThisKeyword) return 'this.m()';
    if (on.kind === SK.SuperKeyword) return 'super.m()';
    if (ts.isCallExpression(on)) return 'f().m()';
    if (!ts.isIdentifier(on)) return 'a.b.m()';
    const sym = checker.getSymbolAtLocation(on);
    if (sym?.declarations?.some(ts.isNamespaceImport)) return 'ns.f()';
    const d = skipAlias(sym)?.declarations?.[0];
    const top = d && ts.isVariableDeclaration(d) && ts.isSourceFile(d.parent.parent.parent);
    return top && isOwnFile(d.getSourceFile().fileName) ? 'mod.m()' : 'x.m()';
  }
  // `const f = make()` inside a function: which function f holds is decided when the code runs
  function isComputedLocal(d) {
    if (!ts.isVariableDeclaration(d) || isFunctionish(d) || !ts.findAncestor(d.parent, ts.isFunctionLike)) return false;
    return !d.initializer || !ts.isIdentifier(skipOuter(d.initializer));
  }
  // The package a declaration without code here belongs to; '' for TypeScript's own library (the globals), undefined for
  // a `declare` in the repository itself
  function packageOf(d) {
    const sf = d.getSourceFile();
    if (program.isSourceFileDefaultLibrary(sf)) return '';
    const [, ...inside] = sf.fileName.split('/node_modules/');
    const parts = inside.pop()?.split('/');
    return parts && (parts[0].startsWith('@') ? `${parts[0]}/${parts[1]}` : parts[0]);
  }
  function place(nameNode, site, kind, decls) {
    // super() is written in the constructor; the name of the base class stands in the extends clause
    const inSite = nameNode && nameNode.pos >= site.pos && nameNode.end <= site.end;
    const at = inSite ? nameNode : site, sf = at.getSourceFile();
    const pos = sf.getLineAndCharacterOfPosition(at.getStart(sf));
    const row = { file: relOf(sf.fileName), line: pos.line + 1, col: pos.character, name: nameNode?.text ?? '', shape: shapeOf(site, kind), targets: [] };
    const why = new Set();
    for (const d of decls) {
      const e = entity(d);
      if (e && typeof e === 'object' && isComputedLocal(e.decl)) why.add('function value: local');
      else if (e && typeof e === 'object') {
        row.targets.push([e.file, e.line, e.name.split('.').pop()]);
        if (e.iface) row.note = 'interface member';
      }
      else why.add(e === 'external' ? 'outside' : e === 'param' ? 'parameter' : 'anonymous');
    }
    const outside = decls.filter((d) => entity(d) === 'external');
    if (!row.targets.length && outside.length) row.package = packageOf(outside[0]);
    if (!row.targets.length) row.why = ['anonymous', 'function value: local', 'parameter', 'outside'].find((w) => why.has(w)) ?? 'unresolved';
    places.push(row);
  }

  // resolve a site; returns number of emitted targets
  function record(nameNode, site, kind, { signatureFallback = true, refOnly = false } = {}) {
    stats.sites++;
    let decls = [];
    if (nameNode) {
      let sym;
      try { sym = checker.getSymbolAtLocation(nameNode); } catch { sym = undefined; }
      if (!sym && nameNode.parent && ts.isShorthandPropertyAssignment(nameNode.parent)) sym = checker.getShorthandAssignmentValueSymbol(nameNode.parent);
      if (sym) decls = declsOfSymbol(sym);
    }
    if (!decls.length && signatureFallback && (ts.isCallExpression(site) || ts.isNewExpression(site) || ts.isTaggedTemplateExpression(site) ||
      ts.isDecorator(site) || ts.isJsxOpeningLikeElement(site))) {
      try {
        const sig = checker.getResolvedSignature(site);
        const d = sig && sig.declaration;
        if (d && !ts.isJSDocSignature(d)) decls = [d];
      } catch { /* ignore */ }
    }
    if (sitesArg && !refOnly && kind !== 'extends') place(nameNode, site, kind, decls);
    if (!decls.length) { if (!refOnly) stats.no_symbol++; return 0; }
    let n = 0;
    for (const d of decls) {
      const e = entity(d);
      if (e === 'external') { if (!refOnly) stats.external_or_dts++; continue; }
      if (e === 'param') { if (!refOnly) stats.param_or_binding++; continue; }
      if (!e) { if (!refOnly) stats.anonymous_target++; continue; }
      if (refOnly) {
        if (!e.fnish && !(ts.isVariableDeclaration(e.decl) && hasCallableType(e.decl))) continue;
        const isGetter = ts.isGetAccessorDeclaration(d);
        emit(site, e, isGetter ? 'get' : 'ref', nameNode);
        n++;
        continue;
      }
      let k = kind;
      if (kind === 'call' && e.iface) k = 'iface';
      emit(site, e, k, nameNode ?? site);
      n++;
      if (e.iface) for (const m of implsOf(e.decl)) {
        const ie = entity(m);
        if (ie && typeof ie === 'object') emit(site, ie, 'impl', nameNode ?? site);
      }
    }
    if (n && !refOnly) stats.resolved_sites++;
    return n;
  }

  // `call` and `apply` as every function has them, not a method that a class of the project or a package calls so
  function isOfFunctions(name) {
    let sym;
    try { sym = checker.getSymbolAtLocation(name); } catch { sym = undefined; }
    return !sym?.declarations?.length || sym.declarations.some((d) => program.isSourceFileDefaultLibrary(d.getSourceFile()));
  }

  function calleeNameNode(expr) {
    expr = skipOuter(expr);
    if (!expr) return undefined;
    if (ts.isIdentifier(expr) || ts.isPrivateIdentifier(expr)) return expr;
    if (ts.isPropertyAccessExpression(expr)) return expr.name;
    if (ts.isElementAccessExpression(expr)) {
      const a = expr.argumentExpression;
      return a && (ts.isStringLiteralLike(a) || ts.isNumericLiteral(a)) ? a : undefined;
    }
    return undefined;
  }

  // ----- the single walk -----
  for (const sf of ownSfs) {
    const rf = real(sf.fileName);
    if (walkedFiles.has(rf)) continue;
    walkedFiles.add(rf);
    const consumed = new Set(); // name nodes already used as a callee

    const markCallee = (nn) => { if (nn) consumed.add(nn); };

    const visit = (node) => {
      if (node.flags & ts.NodeFlags.Ambient) return;
      switch (node.kind) {
        case SK.ImportDeclaration: case SK.ImportEqualsDeclaration: case SK.ExportDeclaration:
        case SK.InterfaceDeclaration: case SK.TypeAliasDeclaration: case SK.JsxClosingElement:
        case SK.JSDoc: case SK.JSDocComment:
          return;
        case SK.ExportAssignment:
          if (ts.isIdentifier(skipOuter(node.expression))) return; // `export default foo` is an export, not a use
          break;
        case SK.HeritageClause:
          if (node.token === SK.ExtendsKeyword && ts.isClassLike(node.parent)) {
            for (const t of node.types) {
              const nn = calleeNameNode(t.expression);
              record(nn, t, 'extends', { signatureFallback: false });
              markCallee(nn);
              visit(t.expression);
            }
          }
          return; // implements / interface extends are type-level
        case SK.CallExpression: {
          const callee = skipOuter(node.expression);
          if (callee.kind === SK.SuperKeyword) {
            let n = record(undefined, node, 'call');
            if (!n) {
              const cls = ts.findAncestor(node, ts.isClassLike);
              const ext = cls?.heritageClauses?.find((h) => h.token === SK.ExtendsKeyword)?.types[0];
              if (ext) {
                if (sitesArg) places.pop();
                record(calleeNameNode(ext.expression), node, 'call', { signatureFallback: false });
              }
            }
            break;
          }
          if (ts.isPropertyAccessExpression(callee) && (callee.name.text === 'call' || callee.name.text === 'apply') && isOfFunctions(callee.name)) {
            const inner = calleeNameNode(callee.expression);
            if (inner) {
              const n = record(inner, node, 'call', { signatureFallback: false });
              if (n) { markCallee(inner); markCallee(callee.name); break; }
              stats.sites--; // retry as a normal call below
              if (sitesArg) places.pop();
            }
          }
          const nn = calleeNameNode(callee);
          record(nn, node, 'call');
          markCallee(nn);
          break;
        }
        case SK.NewExpression: {
          const nn = calleeNameNode(node.expression);
          // prefer the class symbol (constructors map to their class anyway)
          record(nn, node, 'new');
          markCallee(nn);
          break;
        }
        case SK.TaggedTemplateExpression: {
          const nn = calleeNameNode(node.tag);
          record(nn, node, 'tagged');
          markCallee(nn);
          break;
        }
        case SK.JsxOpeningElement: case SK.JsxSelfClosingElement: {
          const tn = node.tagName;
          const isIntrinsic = ts.isIdentifier(tn) && /^[a-z]/.test(tn.text) && !tn.text.includes('.');
          if (!isIntrinsic && !(ts.isJsxNamespacedName && ts.isJsxNamespacedName(tn))) {
            const nn = ts.isPropertyAccessExpression(tn) ? tn.name : (ts.isIdentifier(tn) ? tn : undefined);
            record(nn, node, 'jsx');
            markCallee(nn);
          }
          break;
        }
        case SK.Decorator: {
          let ex = skipOuter(node.expression);
          if (ts.isCallExpression(ex)) {
            const nn = calleeNameNode(ex.expression);
            record(nn, node, 'decorator', { signatureFallback: false });
            markCallee(nn);
            ex.arguments.forEach(visit);
            return;
          }
          const nn = calleeNameNode(ex);
          record(nn, node, 'decorator', { signatureFallback: false });
          markCallee(nn);
          break;
        }
        case SK.Identifier: case SK.PrivateIdentifier: case SK.StringLiteral: {
          if (consumed.has(node)) break;
          maybeRef(node);
          break;
        }
        default:
          break;
      }
      if (ts.isTypeNode(node) && node.kind !== SK.ExpressionWithTypeArguments) return; // type positions
      if (node.kind === SK.ExpressionWithTypeArguments && !ts.isExpressionWithTypeArgumentsInClassExtendsClause?.(node)) return;
      ts.forEachChild(node, visit);
    };

    function maybeRef(id) {
      const p = id.parent;
      if (!p) return;
      if (ts.isStringLiteral(id) && !(ts.isElementAccessExpression(p) && p.argumentExpression === id)) return;
      if (ts.isDeclarationName && ts.isDeclarationName(id) && !ts.isShorthandPropertyAssignment(p)) return;
      if (ts.isPropertyAccessExpression(p) && p.expression === id) {
        // `fn.bind(...)` -> ref to fn; `Foo.bar` -> skip Foo (object position)
        if (p.name.text !== 'bind') return;
      }
      if (ts.isPropertyAccessExpression(p) && p.name === id) {
        const gp = p.parent;
        if (gp && ts.isPropertyAccessExpression(gp) && gp.expression === p && gp.name.text !== 'bind') {
          // `a.b.c`: b is an object being accessed; still record if b is a getter
          return getterOnly(id);
        }
        if (gp && ts.isBinaryExpression(gp) && gp.left === p && ts.isAssignmentOperator(gp.operatorToken.kind)) return;
      }
      if (ts.isQualifiedName(p) || ts.isJsxAttribute(p) || ts.isLabeledStatement(p) || ts.isBreakOrContinueStatement(p) ||
        ts.isMetaProperty(p) || ts.isTypeOfExpression(p) || ts.isDeleteExpression(p) || ts.isNamespaceExportDeclaration?.(p) ||
        ts.isExportSpecifier(p) || ts.isImportSpecifier(p) || ts.isBindingElement(p)) return;
      if (ts.isBinaryExpression(p) && p.left === id && ts.isAssignmentOperator(p.operatorToken.kind)) return;
      if (ts.isPrefixUnaryExpression(p) || ts.isPostfixUnaryExpression(p)) return;
      record(id, id, 'ref', { signatureFallback: false, refOnly: true });
    }
    function getterOnly(nameNode) {
      let sym;
      try { sym = checker.getSymbolAtLocation(nameNode); } catch { return; }
      sym = skipAlias(sym);
      const g = sym?.declarations?.find((d) => ts.isGetAccessorDeclaration(d));
      if (g) { const e = entity(g); if (e && typeof e === 'object') emit(nameNode, e, 'get', nameNode); }
    }

    ts.forEachChild(sf, visit);
  }
  const tWalk = performance.now() - tP - tProg;
  process.stderr.write(`program ${cfg.name}: roots=${cfg.rootNames.length} walked=${ownSfs.length} ` +
    `program_files=${program.getSourceFiles().length} config_errors=${cfg.errors} ` +
    `createProgram=${(tProg / 1000).toFixed(2)}s walk+check=${(tWalk / 1000).toFixed(2)}s\n`);
}

// ---------- write ----------
const header = 'caller_file\tcaller_name\tcaller_line\tcallee_file\tcallee_name\tcallee_line\tkind\tsite_line';
rows.sort();
fs.mkdirSync(path.dirname(path.resolve(outArg)), { recursive: true });
fs.writeFileSync(outArg, header + '\n' + rows.join('\n') + (rows.length ? '\n' : ''));
if (sitesArg) fs.writeFileSync(sitesArg, places.map((p) => JSON.stringify(p) + '\n').join(''));
const total = ((performance.now() - T0) / 1000).toFixed(2);
process.stderr.write(`files_walked=${walkedFiles.size} edges=${rows.length} by_kind=${JSON.stringify(kindCounts)}\n` +
  `stats=${JSON.stringify(stats)}\nruntime_total=${total}s rss=${(process.memoryUsage().rss / 1e6).toFixed(0)}MB out=${outArg}\n`);
