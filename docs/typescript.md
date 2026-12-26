# TypeScript and JavaScript support

`code-intel build --frontend <dir>` indexes TypeScript and JavaScript (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`,
`.mjs`, `.cjs`) with the built-in `typescript` plug-in (tree-sitter-typescript, MIT), and the components of Vue and Svelte (`.vue`,
`.svelte`). `code-intel languages` shows its maturity. Graph paths start with `frontend/`.

A program without an ending, as `bin/www` often is, is read by its first line: `#!/usr/bin/env node` as a `.js` file, for which the next
`package.json` says whether it is a module; `zx` as `.mjs`; `deno`, `bun`, `tsx` and `ts-node` with types, as `.ts`. A first line that starts
one of them through `npx`, `npm exec`, `pnpm`, `yarn` or `bunx`, or gives Node a loader (`node --import tsx`), is followed to it. A
file whose first line names a shell, or nothing, is not indexed.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per source file. Functions (declarations, function expressions, generators, arrows, including ones wrapped in `as` / `satisfies`), classes (abstract too) and their methods, components, hooks, interfaces, type aliases, enums, and exported constants. Also functions and classes inside a function (`outer.inner`), functions written in the object a function returns (`make.save`), class fields that hold a function, and the methods that an interface or an abstract class declares. Each has line spans and `is_test`. |
| L2 imports | IMPORTS through relative paths, `paths` / `baseUrl` of the nearest `tsconfig.json` or `jsconfig.json` (JSONC, with relative `extends` and `references` followed), `imports` of `package.json`, the names that SvelteKit and Nuxt give (`$lib`, `~`, `@`, `~~`, `#shared`, `#server`, and their `alias`), also before the framework has written its own tsconfig, and packages of the same repository (`pnpm-workspace.yaml`, `workspaces` in `package.json`, `file:` and `link:`). `export … from`, `import('./m')` and `require('./m')` link files too. |
| L3 calls | CALLS from inside function, method and arrow bodies (and from top-level code, owned by the File). RENDERS for JSX tags, and USES_HOOK for `useX()` calls in a component or a hook. Each edge records `resolution_tier`, `call_line`, `call_at` (the line and column, in characters, of the name that is called) and `call_kind` (`call`, `new`, `super`, `jsx`, `possible`). |
| L3 values | REFERENCES from what reads a module-level constant to the constant, and from the constant to the function that built its value (`const api = make()`, with `built_by`). They are no calls, but `impact` can follow them. |
| L4 bases | EXTENDS and IMPLEMENTS from a class or interface to each class, interface or type of the project that its head names, also through imports, other names and `export *`. IMPLEMENTS from each method to every one whose place it takes, over several steps too, also when a class inherits the method that an interface asks for (`class Taken extends Plain implements Router`). A method that others take the place of has the mark `metadata.dispatches`: a call of it may run each of them, and `callers`, `impact` and `trace` name such a caller as possible, through that method. A base from an installed package, or one that a call makes (`extends mixed(Base)`), has none. |
| L4 fields | A Field for each property of a class, an interface or an object type, each member of an enum and each key of a validator's object, with its written type and default. READS from whatever reads one, WRITES from whatever sets one, with every line and each value that is written. They are found by the type of the object, never by the name alone. |

## Vue and Svelte components

A `.vue` or `.svelte` file is one component, by the name of the file (`App.vue:App:Component`): that is what an import of the file gives and
what `<App />` shows. The functions of its scripts are symbols as in any other file. The component is the caller of all other code in it:

- what stands in its scripts outside of functions;
- the code of the markup: `@click="save(1)"`, `:title="total()"`, `{{ total() }}`, `v-if`, `v-for`, slots; `onclick={save}`, `{#if}`, `{#each}`,
  `{#await}`, `{@render}`, `use:action`;
- the components that the markup shows (`RENDERS`), `<ItemRow />` as well as `<item-row />`.

A name that the markup gives, as the item of a loop or what a slot hands in, means that value in its element and nowhere else. Each line and
column is that of the file. Markup in another language (`<template lang="pug">`) is not read.

## How a call is resolved

A call links only to the definition its name binds to. Nothing is matched by name across the repository.

- **Per-file binding table.** Each name in a file means one of:
  - an import, with its alias (`{a as b}`, `* as ns`, default, `require` destructuring);
  - a local declaration (hoisted, as in JavaScript);
  - a parameter or inner declaration that shadows a module name.
- **Exports follow the ES rules.** An explicit export beats `export *`. A name that two stars both provide is
  ambiguous and binds nothing, and `default` never passes through a star. A barrel (`index.ts`) resolves to the
  real definition, for a call and for the import itself: `import { Cart } from "./index"` links the file to `Cart` (IMPORTS, or USES_TYPE for
  `import type`) and to `index.ts`, which it loads.
  An import of a default that calls make, `export default connect(state)(memo(Nav))`, leads to what is in the middle, `Nav`; a call of it does not, for
  what `connect` gives is no `Nav`.
- **Method calls use types:** annotations, constructor parameter properties, `this.x = new C()`, `as`, return
  annotations (`Promise<T>` through `await`), element types of arrays, sets and maps (through `for…of`, indexing and
  callbacks such as `.map(x => …)`), interfaces and `extends` chains. A function without a return annotation that
  returns an object literal gives that object: after `const api = make()`, `api.save()` is a call of `make.save`. The
  same holds for an object in a variable: `book.seal()` calls the `seal` written in `const book = { seal() {…} }`. When
  the file writes to `book.seal` later, the link is only `possible`.
- **`instanceof` says the class** where the code runs only if the check holds: the true side of `if`, `? :`, `&&` and a loop, the other
  side of a negated check, and the rest of a block after a negated one that leaves it. A new value ends it.
- **A name for a type stands for that type:** `type Db = Repo<Schema>` with its arguments, `typeof store`, `ReturnType<typeof make>`,
  `Awaited`, `Partial` and the like, and `Entity` for `x: T` in a function with `<T extends Entity>`. Of `A | B`, and of a
  conditional type, every member that can be there is linked: certain when they are one type, `possible` when they are several.
- **Tiers:** `same_file` (confidence 1.0), `import_resolved` (1.0), `receiver_method` (0.8). Where only the type
  checker could choose, for example between two overloads, each candidate gets a `possible` link (0.6) and none a
  certain one. There is no class-hierarchy fan-out: a call on a base type links to the base method, and `impact`
  widens from there.

The design and the alternatives that lost are in [decision 0050](decisions/0050-ts-calls-binding-table.md).

## What a package gives its users is not dead

Whoever installs a package can call what its `package.json` leads to, though nothing in the repository does. So dead code takes as alive:
- what the file behind each entry exports, its own or passed on (`export { X } from`, `export *`, `module.exports`, `export =`), with the reason
  `alive_public_api: given to the users of NAME`. Entries are `exports` with every subpath and pattern, else `main`, `module` and `types`,
  else an `index` beside the `package.json`;
- in every file that an entry leads to, the members of a class that is alive itself, `private` and `#private` ones aside, the class that
  it is built on, and the functions of an object that is alive. A user gets objects in many ways (returned, in a list, handed to a callback, thrown), and each was made by code of
  the package that runs. A class that nothing makes and no entry exports is judged with its members like any other code.

An entry often names a compiled file (`dist/index.js`) that is not in the repository. Its source is the one that the package's own
settings name for it (`entry: { index: 'src/index.ts' }` in a `*.config.*` file, or a script such as `tsup src/index.ts`), else the one an
import from another package of the repository is led to.

A package that says `"private": true` cannot be installed by others, and one without a name or an entry gives nothing. What no entry leads
to is judged like any other code. A package without `exports` also lets its users import any file by its path; that alone keeps nothing alive.

## Test files

Test files are indexed and marked `is_test`: names ending in `.test.*`, `.spec.*` or `.test-d.*`, files under
`__tests__/`, and files under a `test/` or `tests/` folder outside `src/` (inside `src/`, such a folder is often a
feature module). Their calls count, so `impact` lists the tests that exercise a function, and a
function that only tests call is not reported dead. Calls inside `describe(...)` / `it(...)` callbacks belong to
the test File. Mocks (`__mocks__/`) count as test files.

Every other source file that git holds or does not ignore is read, whatever its folder is called, `dist` and `build` included. Left out
are declaration files (`.d.ts`), `node_modules`, and minified JavaScript: `.min.js`, and a `.js`, `.mjs` or `.cjs`
file, or a program without an ending, whose lines average more than 110 bytes with under a tenth of its bytes whitespace, such as a bundler's
`assets/index-<hash>.js` committed next to its source. Its names are the minifier's.

Tests add build time. To leave them out, pass `--exclude '__tests__/' --exclude '*.test.*' --exclude '*.spec.*'`, or put those
patterns under `[exclude]` in `.code-intel.toml`.

## Files with a syntax error

tree-sitter-typescript fails on some valid TypeScript. Two such forms are read all the same: call signatures on lines
of their own without semicolons, and `export type * from`. Any other file with an error is still indexed: only the
top-level statement holding the error is dropped, and the File node carries `metadata.parse_error = true`.

## How it is graded

`eval/oracle/ts_calls_oracle.mjs` asks the TypeScript compiler what each call calls; it never sees the graph. The
[benchmarks page](benchmarks.md) shows what it says of umami, a Next.js app, and valibot, a library for schemas: how many calls have
a certain link to the right definition, outside tests and in tests, how many have none, and how many links the compiler contradicts.
A script writes that page, with the commit that it measured.

## Not handled yet

- Function values passed as arguments (`arr.map(fn)`, `onClick={handler}`) are not CALLS edges.
- Functions in an object literal that is passed to a call are not symbols of their own.
- Generic return types are not instantiated (`first<T>(xs: T[]): T` returns no known type).
- `extends` from a package (`"@tsconfig/node20"`) is not followed in tsconfig files.
