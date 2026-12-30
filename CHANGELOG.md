# Changelog

## The short version

What you can do now, or much faster, by the day it reached `main`. These are days of changes, not releases. The full
list is under [Unreleased](#unreleased).

### 25 December 2026

- **`code-intel diff-impact` only says "will break" where something really breaks**, with the line and the reason. Code
  that just uses what you changed is listed separately.
- **Calls at the top of a script or test file are found too.** Before, `diff-impact` could say "0 affected" there.
- **Change a limit, a timeout or a table, and `diff-impact` names the lines that read it**, in Python and Go, and in
  TypeScript and JavaScript if it is exported.
- **`diff-impact` and `prepush` give you the command that runs the right tests**, now for Go, Rust, JavaScript and
  TypeScript too.
- **`code-intel impact NAME` gives the lines of each function it lists, not just its first ten.** What does not fit is
  counted.
- **Your first review with the graph starts sooner**, with Claude or with `--no-model`: it reuses the graph that
  `code-intel build` already made.
- **Rust: `code-intel callers` finds who uses a constant or a procedural macro, and who passes a function along.**
- **Express, Fastify, Hono and NestJS: routes are found even when their path is built from constants**, including a
  Fastify plugin's prefix and a NestJS route's version.

### 24 December 2026

- **Review a GitHub pull request by its number:** `code-intel review --pr 123`. Your branch and files stay as they are.
  It needs the `gh` program.
- **Get a review sooner:** `code-intel review --quick`, with Codex. On 36 changes it usually took about 60 % of the time
  and cost about one and a half times as much. Whether it finds as much is not proven.
- **Ask how something works:** `code-intel explain task boards`, or ask your agent. You get the code, from where it
  begins, and what your docs say about it.
- **See who reads a field, who sets it, and to what:** `code-intel callers Order.total`, in Python, TypeScript,
  JavaScript, Go and Rust.
- **Vue and Svelte components are in the graph**, so a function that only a component uses now shows that use.
- **`code-intel explore` is one drawing now:** what the project is made of, what depends on what, and in red what can
  break.
- **Answers come sooner after an edit.** In two Python projects we measured, the wait was about half as long. Changing a
  version or a dependency in `package.json` or `pyproject.toml` no longer rebuilds everything.
- **Your agent asks once who uses a function** and gets the lines with their code. In a very long list, the rest come as
  file and line.

### 23 December 2026

- **Answers match your code as it is now**, committed or not, in Python, TypeScript and JavaScript, and since the 24th
  in Go. After an edit in another language, you are told which file has changed.
- **`code-intel review` covers everything a pull request from your branch would hold**, including what you have not
  committed yet.
- **Reviews say how severe their issues are, worst first.**
- **A plain `code-intel review` uses Codex if you are logged in there**, and Claude otherwise.
- **Requests made with `fetch`, axios or another known client are linked to their route, however your TypeScript project
  is laid out.** `code-intel callers HANDLER` names the function that sends the request.
- **`code-intel callers NAME` gives the line of each call**, not only the function it is in; since the 24th, for all of
  them.
- **Your agent can get the code of one function, or of several at once**, with the `context` tool. For a very long one
  it gets the beginning, and where the rest is.
- **Go: `code-intel callers` on a type names who uses it**, and a call through an interface in your project leads to
  every method it may run.

## Unreleased

### Security
- **What you hide from git is left out where code-intel hands something on.** You can edit a file and tell git not to see the edit (`git
  update-index --skip-worktree` or `--assume-unchanged`), a password for example. The graph has that edit, for you and your own agent. These
  took it from there and handed it on: the pages of `code-intel docs` (docstrings, names of functions, counts of callers), the report of
  `code-intel pr` (names and lines of functions that call what changed), what `code-intel synthesize` asks a model, the comments and the names
  of functions that `build --enrich` uploads to Pinecone, the texts of all symbols that a build sends to Google when `GCP_CREDENTIALS_JSON` or
  `GOOGLE_CREDENTIALS_JSON` is set, and `code-intel serve` for other machines (`--host`, `--allowed-host`). `docs` and `pr` did so in plain
  use, the others with a key or such an option. Now they work from git's version of the file, on a second graph that is made for that run. A
  build with `--enrich` also takes back the comments of such an edit that it uploaded before, and `docs` drops an old summary of a page that
  covers such a file.
  One way is still open: beside a language whose update takes long (Rust, for example) a question can take a hidden change of a settings file such
  as `pyproject.toml` into the graph without a note of it, and then the name of a script in it, say, is still handed on.
  If a password stood in such an edit: change it, run `code-intel docs` again, and look through the pages, reports and summaries that you have
  already committed or posted. Nothing can take those back for you.
- **`code-intel review` sends no change that you hide from git in the folders that you name either, or behind a link.** It still read the
  file from the disk where it lies in packages of your project (`--site-packages`, `CODE_INTEL_SITE_PACKAGES`, a `.venv` that is
  tracked), where a link leads to it, one in a `--docs-root` folder or in the project, a new one too, and on a Mac where you type its
  folder in other letters. Now it reads what git holds there as well.
- **`code-intel review` sends no change that you hide from git.** You can edit a file and tell git not to see the edit
  (`git update-index --skip-worktree` or `--assume-unchanged`), as people do with a password in a settings file. A
  `code-intel review` of uncommitted changes still read the file from the disk: a line of it that uses what you changed, or a
  function or test that calls it, was sent to Codex or Claude and could stand in the report. That was so since a review
  can ask a model (16 December 2026). Now a review reads what git holds of such a file. `--docs-root` with a folder of your
  project also read files that git ignores; now it leaves them out. If a password stood in such a file and you have reviewed
  uncommitted changes with a model, or used `--docs-root`, change the password. This is about `review`; `docs`,
  `pr`, `synthesize`, `serve --host` and uploads with a Pinecone or Google key still take such a file from your disk; that is
  being changed.
- **`code-intel review --backend codex` has no shell any more.** It ran commands to read the change, and such a command could
  read your other files and see your tokens. Now it reads the change with three tools of code-intel's own, which look
  nowhere else. It needs codex 0.147 or newer.
- **`code-intel docs` deletes only pages that it wrote, and writes only into the docs folder.** The list of its pages,
  `docs.json`, is a file of the repository, so its names are checked now: a page is deleted only with a name that `docs`
  gives, behind no link, and with the line that all its pages have. In the docs folder a file that is a link is replaced and
  never written through, and a linked `modules` folder is refused. A docs folder that a link takes out of the repository is
  refused too, unless `--out` names the place. Update if you run `code-intel docs` on repositories of people you do not know.
- **What code-intel writes in a repository stays there, also when the repository brings a link.** A link could take a file of
  code-intel, or a whole folder of them, to another place on your disk. Now the review's cache, the search hook and its index
  are not written while `.code-intel` is a link or holds one, and the command names the link; what is stored there is still
  read. `setup --review`, `synthesize` and `backfill-features` refuse a folder that a link takes out of the repository, and
  replace a file that is a link. Plain `setup` still follows a linked `.claude`, `.codex` or `.cursor`, and adds only its own
  entry. Update if you use code-intel in repositories of people you do not know.
- **A build deletes and copies only folders that it made, also when a repository brings a `.code-intel` of its own.** What lay in
  `.code-intel/graphs`, or in a folder `graphs` beside the file that `--db` names, was taken for older graphs of ours. Now a folder
  counts as a graph only with a name that a build gives, and nothing else is read, copied or deleted. A build stops
  when `.code-intel` is a link or holds one, and says which. Worktrees can still share one graph through a link: every question is
  answered, and you build it where it lies, or name it with `--db`. A graph from before builds were kept in `graphs/` is still
  read, and the next build after it is a full one. Update if you build repositories of people you do not know.
- **`code-intel review --run-tests` has changed.** It now uses offline Docker workers with a trusted local
  `--test-image`. When tests cannot run, the review explains why and continues. For a change you trust,
  `--run-tests-here` runs pytest on this machine in a separate copy with a clean environment. This local option
  can access your files, network and credentials. Use `--test-python` and `--test-env` only with this option.
- **The codex check of a review ran with the user's own Codex setup.** With the codex CLI installed, it checks what Claude
  found in a `code-intel review`. The call read your Codex config file and started the MCP servers named there. Your
  personal `AGENTS.md` and the names of your skills stood in its prompt, and the whole text of a skill when a changed line
  had its name behind a dollar sign. It could also run commands that read any file and your environment. Now it has no
  shell. Of your Codex setup it has the login, the `.env` file beside it and the model provider you chose, nothing else. It
  needs codex 0.147 or newer. With an older one, or when codex keeps your login in the system's keychain, Claude checks, and
  the review says what to do.
- **The GitHub Action and the review load only installed Python modules.** Python also looked in the folder of the
  checked-out repository, so code of a pull request could be loaded in place of one of its own modules. Update the Action
  if your workflow runs on `pull_request_target`, or on `pull_request` with a token that may write or on your own runners.
  On `pull_request` with GitHub's defaults, a fork's code had a token that may only read. In `code-intel review` it
  concerned `--backend codex --graph-tools` and `CODE_INTEL_REVIEW_AT_ONCE=1`.
- **`code-intel build` runs nothing that the code it reads names as a base class.** To list the methods of a base class of
  the standard library, the build imported and asked for what the code names, and some of what can be named there runs
  code, on a Mac also code of the repository. The name is only looked up now. Update if you build repositories or pull
  requests of people you do not know.
- **A stored graph is read as data and runs nothing.** `code-intel build --incremental` and the other commands that read
  `.code-intel/` trusted what lies there, and a repository can bring that folder with it. So can a pull request, in the
  GitHub Action. A stored graph that holds anything but a graph is refused, and the next build makes it new. The search
  hook of `code-intel setup --grep-hook` starts the Python that runs it, and no program that a file in that folder names.
  Update if you run code-intel on repositories or pull requests of people you do not know.
- **A review of uncommitted work could send the text of a file that git ignores to a model.** This concerns every
  `code-intel review` of uncommitted work that asked a model, with or without options, since the command was added
  (2026-12-16). The model names the places it found a problem at, and the review looked each place up on the disk
  without asking whether git ignores the file. So lines of an ignored file, such as local settings with a password in
  them, could go into a question to the model. That happened when a model named the file, for example because the
  change imports it, or when a file of findings given to `--verify` did. With `--units` a line of the change could do it
  too, if it was written to look like a diff of the ignored file. Reviews of commits were not affected: they read the
  commit, not the folder.

  Now such a place is looked up only in files that git holds and in new ones that it does not ignore.

  **What to do:** if you reviewed uncommitted work beside ignored files that hold a password or key, change it.

- **Text of files that git ignores could reach a model, a graph and the generated docs.** It happened when a symbolic
  link led to such a file: a tracked file or folder replaced by the link, or a new link beside the code. The text behind
  the link was read as if it were the project's own.
  - `code-intel review` of uncommitted work could send it to the model you use: a function from the file, or the whole
    file when it did not parse as code, such as a `.env`. A review of committed changes was not affected.
  - `code-intel build` stored it in the graph, so answers, `code-intel docs` and `code-intel plan` could show it.

  A link that leads out of the repository did the same. Three kinds of ignored files were read without any link:
  `AGENTS.md` files (their first paragraph), TypeScript API and feature-flag modules at fixed places, and `.def` and
  `.pyi` files beside the code. Now a build reads source only from files git holds, and nothing behind a link that leads
  out of the repository or to a file git ignores. When git gives no answer about a file behind a link, it is not read.
  The build and the review name what they left out.

  **What to do:** if a password or key was behind such a link, change it. The next build makes the graph anew, but the
  revision before it stays on disk until later builds replace it. To remove it at once, delete `.code-intel/graphs` and
  build again.

### Added
- `code-intel review --decider COMMAND` leaves out what the author of a change has already said in its description or in a comment beside the place, with a small model of your own that COMMAND asks. It is off by default; `CODE_INTEL_DECIDER` sets it for every review, and a project under review cannot.
- Callers and impact show more reads and writes of TypeScript fields, including reads through destructuring and aliases of results from calls that receive a described object. They also show calls to described keys that hold functions. Review shows possible remaining uses when a described field is removed.
- If you have built the project on this machine, the first question in a new clone or worktree can now answer
  without building the whole project again. It includes edits you have yet to commit.
- The Codex graph reviewer reuses a finished review of the same inputs in the same clone. Each invocation applies its own output format and exit gate. Use `--refresh-review` to ask again or `--no-cache` to skip the cache.
- **A constant that a change takes away while a file still imports it is a finding in TypeScript and JavaScript, too** (`removed-still-referenced`), as in Python and Go: in `code-intel review`, `pr` and `prepush`, with the places. They said nothing.
  It is raised where the names in the code show that nothing gives the constant any more. Where something else can give the name now, such as a package or an object, nothing is raised, and neither where the project's `.gitignore` leaves the file out: an install step can make it.
- **A review by Codex answers at the speed that you chose in Codex.** With `/fast` or `/ultrafast` all else in Codex was quick, and `code-intel review` waited at the standard speed. It costs what that speed
  costs: with `gpt-6.2-sol` 2 times the standard price for fast and 3 times for ultrafast (6 times from 1 March 2027). The first line of the review says the speed and its price, and the last line has the dollars.
  `code-intel review --speed standard` is the way back to the standard price, and `--speed fast` or `--speed ultrafast` asks for one quick review. If you chose no speed, nothing changes.
- **This page begins with a short version.** What you can do now with the changes of a day, in a few lines and with the command.
  The full list stays below.
- **Python: a function that a function gives back is followed.** `make()()`, `make = outer()` and then `make()`, a fixture that gives a function back, `self.make = outer()` and
  then `self.make()`: the call leads to the function that runs, and what it returns has its type. However many functions stand in a row, each giving back what the
  next one gives, the last one is found, and no length of such a row ends a build.
  Where a type is written for such a function (`def make() -> Handler:`), who calls it is a caller of that type's `__call__`, too.
  Of one of several classes, `kind = Proxy if test else Mock`, `kind().start()` leads to `start`.
- **Rust: who uses a constant.** `callers` of a `const`, a `static` or an associated constant said "No callers" and listed lines of text, and `impact`
  said "0 dependents". Now they name the functions, types, signatures and other constants that use it, each with its place: in an array's length, a
  pattern, a const argument, a format string (`"{LEN}"`), a macro. Who sets a `static mut` is told as well, and a call on a static that the function
  itself declares, `ONCE.get_or_init(f)`, has its link.
- **Rust: a method that a type has only through `impl<T: Named> Tag for T` has its callers.** `orange.tag()` had no link, so `callers tag` said that
  nobody calls it. Now it leads to that impl where the trait is in scope and the type meets the bounds, by the project's own impls and derives;
  where nobody here can say that (a type of another crate as a `Future`), the call is a possible one.
- **A handler that stands in an object is a function of its own.** `app.route({ method: "GET", url: "/orders", handler: async (req) => load(req.id) })`
  is how Fastify's documentation declares a route, and `callers load` named the file. It names the handler now, and the route leads to it: also for
  `handler(req) { ... }`, `{ handler }`, `app.get("/orders", { handler })` and `const route = { ... }; app.route(route)`. So does
  `register({ name: "loadScene", perform: () => ... })` in a project of any kind, where a text beside the function says what it is for.
  Existing graphs are rebuilt once.
- **Rust: `callers` and `impact` of a procedural macro name who uses it.** In a workspace with a crate of macros nobody was linked to `#[proc_macro]`,
  `#[proc_macro_attribute]` and `#[proc_macro_derive(Show)]` functions. Now `seven!()`, `#[traced]` and `#[derive(Show)]` lead to them with their
  line, by a path, a `use`, a glob, another name, and through the crates that hand them on.
- **A changed constant names who reads it, in Python, TypeScript, JavaScript and Go.** You change a limit, a timeout or a table at
  the top of a file, and `diff-impact`, the MCP tool and the explorer now say where its value is read, in the
  files that your diff does not touch, too: `conf.py:BASE changed: read at conf.py:2, pay.py:6, pay.py:10 (through TIMEOUT)`.
  Before, they said "code outside every function and class changed; what reads it is not followed".
  - A constant that is made from the changed one is followed: with `TIMEOUT = BASE * 2`, who reads `TIMEOUT` is named too. (Not yet through `A, B = BASE * 2, 1` and
    `A += BASE`: the place itself is named.)
  - The comment on a pull request says how many values changed, at how many places they are used, and which are new since its last
    report. The tests that run who reads them stand among the tests to run.
  - In Go, a constant that repeats the one above it, or counts with `iota`, changes with it, though its own line did not.
  - A file gets a constant of its own over one that it gave on, or in Go one moves to another file and has another value now: it
    is named as `added` where a line that you did not touch reads it.
  - Other quotes, brackets or line breaks, and a comment on its line, are no change of a value (in Go and Rust another kind of text is one,
    `` `a` `` for `"a"`, and in C a comment behind a `#define`). Text in a JSX element is compared as it stands.
  - A constant of Rust and a `#define` of C are named with their change as well, and the old sentence stays beside them until the graph knows
    who reads them.
  - The old sentence also stays for a line that holds more than such a value: the body of a loop, `DEBUG = app.debug = False`.
  - In TypeScript and JavaScript the old sentence stays beside the answer: who takes the type of a constant (`typeof LIMIT`) has no link yet.
- **Rust: whoever hands a function over has a link to it.** `app.add_systems(Update, (first, second).chain())`, `.map(Shape::area)`,
  `Hold { run }` or a `static` table of functions named a function, and `callers` and `impact` of it said that nobody uses it. Now they
  name who hands it over, with the line. The link holds each line and column in the order of the source, so `(first, second)` and
  `(second, first)` can be told apart, also in a macro's arguments.
- **`code-intel dead` answers for React components and hooks, and calls no export dead because no code imports its file.** A component or a hook that nobody
  renders, imports or calls is listed with its line, and one that only an unused one renders is "unreachable", as with functions. A tag, `lazy`, `dynamic`,
  `memo`, `as={Card}`, a story of Storybook and an import in an `.mdx` or `.astro` page (or a `.md` page of Docusaurus) are uses; `Card.displayName = "Card"`
  is none. `--kind component` and `--kind hook` ask for them alone. A framework loads a route module or an endpoint by its place, and its exports were told dead:
  `load` of SvelteKit, `GET` of Astro, `loader` of React Router, a composable that Nuxt imports by itself. What a file exports that no import names, or
  whose default export no import takes, is possibly dead now, not confirmed, and so is what only a page of Vue, Svelte, Astro, MDX or HTML names. The
  answer has one row for each file whose code no import in another TypeScript, JavaScript, Vue or Svelte file names, tests aside: a forgotten file
  stands there, and such a route.
- **A class that is written as a value is a symbol, in TypeScript and JavaScript, and mixins are followed.** `const Shop = class {}`, `{ Shop: class {} }`,
  `export default class extends Base {}`, `static Inner = class {}` and a class that a function gives back had none, so nobody could ask for it, `callers`
  knew no call of its methods, and whoever changed `Base.open` was not told that it is overridden there. With `const walks = (Base) => class extends Base
  { walk() {} }` and `class Dog extends walks(Animal) {}` a Dog has the methods of both, through several mixins, too, and `impact` of a method of Animal
  names those that take its place. What a call gives the function is its base: one that several calls give is a possible one of each. Existing graphs are
  rebuilt once.
- **Calls between Go and C have links.** Where a Go file has `import "C"`, `C.price(n)` now leads to the C function, also one in the comment
  above the import, in a header or in a C++ file, and C code leads to the Go function that it calls by `//export`. Before, `callers` of
  such a function named nobody, and `code-intel dead` listed it. C code of other modules in `vendor/` is left out now, as Go code there is.
  - Your next build builds the graph once in full.
- **A request that is sent through a function of the project leads to its route.** `get("/orders")`, where `get` hands the address on until some
  `fetch(url)` sends it, is a request of that call now: `callers` and `impact` of the handler lead to the page, also through a hook, a class with
  a base address, and functions that put the address together. Before, only a call of `fetch` or of a known client was one. Your next build
  builds the graph once in full.
- **Python: a function that a function gives back is followed.** A test that calls `make().total()`, with a pytest fixture that ends in `return _make`, had no link
  to `_make` nor to `Cart.total`, so "which tests cover it" left it out. The same in plain code: `outer()()`, `f = outer(); f()`, a lambda or a class that is
  given back, one that is kept in an attribute, and one of two.
- **`code-intel review` tells a released Go name that stays and is something else now.** A function takes or gives other types, a field has another
  type, an interface asks for one more method: whoever uses your module no longer compiles, and the review said nothing. It says so once, with
  the text of the release beside the new one, as a warning where a call as it stands breaks (also `Load(nil)` or `Count(1)` for a function that
  gets type parameters), and as a note where only code that takes the function for a value does.
- **Python: a call on what a property gives has a link, also without a written type.** `shop.cart.total()` leads to `Cart.total` when the
  property `cart` returns a `Cart()`, a field that holds one, or what another property gives. Existing graphs are rebuilt once.
- **Rust: what stands in a macro call is read as the items that it is.** `cfg_fs! { pub mod fs; }`, `cfg_if! { if #[cfg(unix)] { .. } else { .. } }`,
  `pin_project! { pub struct Take<T> { .. } }` and `lazy_static! { static ref TABLE: T = make(); }` were a bag of words: no symbol, no caller, and the
  file of such a `mod` stood in no module. In tokio that hid more than half of all calls. A function that only a macro gets is suspected at most,
  never told dead.
- **A JavaScript or TypeScript program without a file ending is in the graph.** A command such as `bin/www` that begins with `#!/usr/bin/env node` was left out: nobody
  called what it calls, and a review that saw a function removed did not say that the command still uses it. Its first line now says how it is read, with `node`, `deno`,
  `bun`, `tsx`, `ts-node` or `zx`, also behind `npx`, `npm exec`, `pnpm exec`, `yarn` or `bunx`. Existing graphs are rebuilt once.
- **Python: who reads and who sets `router = APIRouter()`.** Only a name in capitals at the top of a file was known, so `callers router` found
  nothing, though each route of the file is made with it. Every name that a statement at the top of a file sets is there now, with who reads
  it and who sets it, to what, also through an import under another name. As a field, it is found by its name, `router` or
  `shop/users.py:router`, and stands in no search, group or list of dead code. A name that a function, a class or one field has keeps its
  answer, with the variables named below it. Existing graphs are rebuilt once.
  A review that brings the graph up to date names the first of these users in the order of a fresh build; they stood behind all others.
- **Rust: the graph knows who reads and who sets each field.** `order.paid`, `order.total += 1`, `Order { paid: true }`, `order.lines[0] = line`,
  patterns, tuple and variant fields count, each with its line and with what is put in, also inside `assert!`, `println!` and `matches!`.
  `Order { total, .. } => *total = 1` sets it, too. `&mut order.total`, which others may set, counts as possible. Asked for `Price.rate`, where `rate` is a
  field and a method, `callers` and `impact` answer for both.
- **Rust: a call of a project's own trait on another crate's value has a possible link.** With `use crate::RequestPartsExt;` the call
  `request.into_parts().0.extract()` had none, for nobody here can say what type `into_parts()` gives. Where one trait in scope has the
  method and no type of the project has one of that name, the call may be it.
- **A TypeScript function that is written in the call that gets it is a symbol:** `app.get("/x", (c) => load(c))`, `socket.on("done", () => …)`.
  `callers` and `impact` name the route or the event, where they named the function around it or the file. Only where the call says a text, a
  path or an event; in a test file the calls stay the file's. Existing graphs are rebuilt once.
- `docs/benchmarks.md` shows Go, Rust and TypeScript projects beside the Python ones: how many of a project's calls have a link to the
  definition that the language's own compiler names, and how many links it contradicts or cannot judge (`eval/doc_numbers.py --calls`).
  Every number is measured anew, by judges that now ask at the place of the call and read calls inside Rust macros, and 1.000 stands only
  where no graded link is contradicted.
- **Python: a call on a value without a type has links.** In `def pay(cart): cart.clear(); return cart.total()` both calls now lead to each
  class that has everything the code uses on `cart` and takes the arguments, as possible (0.6), never as certain. `code-intel callers` says
  why, and names those who surely call first. A value that can be one of Python's own types (`match.group(1)`) has none. A review also names
  a call with `*` or `**` that can never fit: `total(*args)` when `total` begins to need `currency` by name. Existing graphs are rebuilt once.
- **The graph knows the fields of TypeScript and JavaScript code, who reads them, and who sets them to what.** `code-intel callers Order.total` names each place that sets
  `total`, with the value that is written there, and each that reads it. Each property of a class, an interface or an object type, each member of an enum and each key of
  a validator's object (`z.object({ id: z.string() })`) is a symbol with its written type and default. A field is found by the type of its object: `till.count = 4`,
  `{ count: 4 }` where a type is declared, `new Till(4)`, `<Item name="a" />`, `const { count } = till`. Existing graphs are rebuilt once.
- **A Python program without a file ending is in the graph.** A command such as `bin/ship` that begins with `#!/usr/bin/env python3` was left out: nobody called
  its functions, and a review did not see an edit of it. Its first line now says what it is written in, also with `uv run --script`, `python3.12` or `pypy3`.
  - A Python file that is loaded by its path is linked, with or without an ending: `runpy.run_path`, `SourceFileLoader` and
    `spec_from_file_location`, where the text says the path. Tests of such a program are its callers now. Existing graphs are rebuilt once.
- **`code-intel review --quick`: a review by Codex that shows the problems sooner.** The model wrote down every function that it
  walked through and a fix for each problem, and that was most of the wait. With `--quick` it walks them in its head and writes of
  each problem the place, one sentence, how severe it is, and the one other place that decides. It is asked twice at the same time,
  and what both say of one place is one problem when they agree on whether it is old, and both grade it or neither does. These stand
  on your screen first. How each comes about and its fix are asked for then, and come below them. On 36 changes from open source
  projects, 30 of them known from other tests, two such answers found about as many serious problems as the longer one (24 against
  23), usually in about 60 % of the time and for about one and a half times the price: a tie, no proof that it is as good. The JSON
  and the markdown hold it all, so they wait for the fixes; the file of `--out` has the problems before that. When a long change is
  read twice and one answer about a part of it does not come, a note says so. And in every review by Codex alone, what you edit while
  it reads no longer gets into the code that is shown beside a problem.
- **`code-intel review --pr NUMBER` reviews a pull request on GitHub** as it was last pushed. It is read through the `gh` CLI;
  commits that are not here yet are fetched, and your branch and files stay as they are. What its author
  names and accepts there is left out and still counts for `--fail-on`, and a review with the graph also checks its title and description
  against the change.
- **A Go call that a changed signature breaks is told.** `Price(x int)` becomes `Price(x int64)` or gets another parameter, and a call that
  the change did not touch no longer compiles. The review said nothing where the function stayed in its file. It now names the calls
  that Go surely refuses, with the old signature and the new one: by the number of values and results, and by their types.
  `Price(1)` is none of them, for a constant takes the type that is asked for. A call that hands on a whole list, `Price(all...)`, is
  judged as well, and one that writes its type arguments, `Price[int](x)`. Two types are compared as Go does (Go spec, "Type identity"):
  a `Bag[int]`, declared as `type Bag[T any] []T`, fits `[]int`. Not told: what a type parameter stands for where the call does not
  write it, and whether a type has the methods that an interface asks for, but for one that is an interface itself.
  A field's tag that is written with escapes counts by its bytes, as in Go: a struct with `\xc3\xa9` in one was held for another type.
- **Go: each link of a call knows its own call.** Beside the line of the whole call, a link says where the called name begins
  (`call_at`: its line, and the characters before it there). So `goods.price(2) + shipping.price(2, 3)`, or the steps of a chain over several
  lines, are told apart. A link whose name does not stand in the text has none.
- **The explorer finds a field and shows who reads it and who sets it.** Search for `total` or `Till.total`: its page names each function
  that reads the field and each that sets it, with the lines and with what is written there. The page of a constant or of a Go package
  variable names who sets it, too. In Go and Python projects.
- **`explain`: "how does X work" in one answer.** Ask your agent to explain a feature in your own words ("messages and bells", "task boards")
  and it gets the code that the topic runs through, from the command or route where it begins down the calls, the constants, and what your
  README and docs say of it, in one call. Before, it asked for one function after the other or read the files. A word that no function has is
  shown where it does stand; of a settings file, a `.env` or a file whose changes you hide from git only the place, never the text, which can
  be a key. In the terminal: `code-intel explain task boards`. Run `code-intel setup` once more for the rule that tells your agent to start
  there.
  - `context` with a lot of code stays an answer, too. Claude Code put one of more than 50,000 characters into a file, and Codex cut the
    middle out of one of more than 10,000 tokens. For Codex `code-intel setup` now writes a higher limit for both tools (from Codex 0.152 on);
    until you run it again, they give Codex an answer that fits.
- **`code-intel review` reads the text of your open pull request by itself.** An issue that its author names and accepts is left out, as with
  `--description`. The text comes from the event of the GitHub run or through `gh`, wherever a review takes in the pull request's
  commits, as the plain command on its branch does; a review of open edits alone (`code-intel review HEAD`) does not ask. What is left out
  that way still counts for `--fail-on`. `--no-description` turns it off.
- **Python: `callers` of a pytest fixture names the tests that use it.** A test calls each fixture that pytest runs for it: by a parameter
  of its name, by `@pytest.mark.usefixtures` or by `request.getfixturevalue("name")`. One with `autouse=True` is called by the `conftest.py`,
  the test file or the class that holds it. Before, a fixture had no callers. Existing graphs are rebuilt once.
  - A name from `from module import *` is no longer taken for another one that a single function of the file imports itself. A call of it had
    a link to that other one, given as certain.
- **Python: who reads a field, and who sets it, to what.** Each field of a class is in the graph with its type and default, and each function
  that reads or sets it is linked, with the lines and the written values: `order.total = 4`, `order.total += 1`, `Order(4)`, `case Order(total)`.
  No type checker is needed for it.
- **`callers` of a Rust type names who builds it and who takes it apart.** `Twig { x: 1 }`, `Leaf(1)`, `.map(Leaf)`,
  `Kind::Named { .. }` and the patterns in `let`, `match`, `if let`, parameters and `matches!` count, with their lines,
  also inside `tokio::select!` or `json!`. Add a field, and the compiler stops at these places, unless they say `..`.
  Before, none of them was in the answer. A place in a macro that stands outside a function
  (`thread_local! { .. }`) or in the body of a `macro_rules!` is not named.
- **Vue and Svelte components are part of the graph.** A `.vue` or `.svelte` file is a component, by the name of the file. What its scripts and its markup
  call, show and hand on has links, as in any TypeScript file: `@click="save(1)"`, `{{ total() }}`, `<item-row />`, `{#each load() as item}`, `use:tooltip`.
  So a function that only a component uses has a user, and a request of a component reaches its route. Existing graphs are rebuilt once.
- **Python: who reads a field, and who sets it, to what.** With the type checker (`CODE_INTEL_CHECKER=1`), each field of a class is in the
  graph with its type and default, and each function that reads or sets it is linked, with the lines and the written values:
  `order.total = 4`, `Order(4)`, `Order(*row)`, `case Order(total)`. Without the checker nothing changes.
- **Go: the graph knows who reads and who sets a field, a constant and a package variable.** Each field of a struct with a name, each constant and each
  package variable is a symbol, and each place that reads or sets one is linked, with its line and with what is put in: `t.count = 4`, `Till{count: 4}`,
  `t.count++`, also through embedded types. `&t.count`, which others may set, counts as possible. Where systems declare one each, the file's own is meant.
- **The graph has a kind for fields, and links for who reads and who sets them.** `Field`, `READS` and `WRITES` will say who takes the value
  of `order.total`, who sets it, and to what. Nothing changes in the answers yet: TypeScript, Go and Python fill them in, each with an item of
  its own.
- **Rust: who calls a method through its trait.** With `for flag in FLAGS.iter() { flag.name_long() }` over `&dyn Flag`,
  `callers`, `impact` and `trace` of `<Threads as Flag>::name_long` show these calls, as possible ones. They showed none.
- **"What is built on this class?" has an answer in TypeScript and JavaScript.** A class or interface is linked to each class, interface or type of the
  project that its head names with `extends` or `implements`, also through an import, another name or `export *`. So `impact` of a base class names the
  classes below it, and `context` shows what a class is built on. Before, no TypeScript class had these links. Existing graphs are rebuilt once.
- **`context` gives an agent the code of a symbol, and answers for several names at once.** It gave the signature and the callers, so
  the agent opened the file next. Now the whole definition stands in the answer, with its line numbers, its decorators and the comment
  on it, as the file is at that moment, also when it was edited after the last build. Of a long one the answer has the first 12,000
  characters and says where the others are; `include=["code"]` gives five times as much. `context("total, Cart.add")` asks for two.
  Beside a syntax error a function is shown whole or not at all: then the answer names the line that cannot be read.
- **Python: a call on what a pytest fixture gives has a link.** In `def test_total(cart): cart.total()` the call now leads to `Cart.total`
  when the fixture `cart` returns or yields a `Cart`. The fixture is the one that pytest finds: in the class, in the file, in the nearest
  `conftest.py`. So `impact` and `callers` name tests that they missed. Existing graphs are rebuilt once.
- **`code-intel review` holds a call against what it reaches now.** Change one import line, so that `price` comes from another
  module, or take a method from a class whose base has one of that name, and each call that no longer fits its arguments is
  reported, also in files the change does not touch. Until now only calls on changed lines, and those of a definition that itself
  changed, were checked. The message says which definition the calls reached before.
- **Python links from a type checker, to try out.** With `CODE_INTEL_CHECKER=1`, and `pyrefly==1.5.3` installed beside code-intel, a
  build asks [pyrefly](https://pyrefly.org) which definition each name leads to, and goes on by its own rules where pyrefly says
  nothing. No code and no settings of the project are used. Off by default: an update takes about a second longer with it.
- `eval/oracle/ts_calls_oracle.mjs --sites` names the package that a call leads to when its function is not in the
  repository.
- **Frontend requests lead to the backend, in any TypeScript project.** Until now they were found in one folder layout only
  (`packages/app/src/api`), for a client named `request` and for `fetchEventSource`. Now a request is known by where its function comes from: `fetch` and the
  other requests of the platform and of node, or a known client through its import (axios, ky, got, ofetch, undici, node-fetch,
  cross-fetch, superagent, fetch-event-source). Constants and the base address of `axios.create` are followed through files.
  The function that sends a request `CALLS` the route's handler, so `callers`, `impact` and `trace` of a handler show the
  frontend that depends on it. What cannot be read gives a possible link at 0.6. `api_surface` takes any file as `module`,
  and names the packages that are given an address but are not known as clients.
  The settings `[api_clients]`, `[typescript]`, `[community]` and `[coupling]` of `.code-intel.toml` did nothing and are gone.
- **`code-intel review` ends with what its model calls cost at the maker's API price,** for example `Estimated API price: 0.43
  to 0.49 dollars (141,000 tokens in, 110,000 of them cached, 3,400 out)`. Every call is in it, a second answer, a retry and the
  check by another model too. It is there also when you use a login on a plan, where these calls have no bill of their own.
  It is worked out from the tokens that each call reports. Two numbers mean that codex did not say how much of the input went
  into a cache, which OpenAI bills higher. In the JSON: `stats.api_price` and, call by call, `stats.model_calls`.
- **Storybook's story files are in use.** Files that `stories` in a project's `.storybook/main` names are not reported
  as dead code.
- `eval/oracle` judges every call place of a TypeScript, Go or Rust repository by the language's own compiler or
  analyzer, and counts the calls that a graph links rightly, wrongly or not at all.
- **`code-intel review`: a change reviewed with the code graph.** It builds the graphs of both sides of a diff in
  memory (cached by git tree) and compares them, so every finding is a fact about the code with `path:line`
  evidence, including the call sites in files the change never touched. Its graph rules catch a call that no longer
  binds, a removed or renamed name still in use, a changed contract where a caller uses the result, a public API
  break, a data-model field still used elsewhere, and lines that undo a recent fix, among others. `--no-model` runs
  them alone and offline, `--fail-on` makes them a CI gate, and `code-intel pr` and `code-intel prepush` show the
  same findings. The checks also hold the description to the diff: they flag a "no behaviour change" that breaks
  callers, a change the description never names, and a rename or a test it claims that the diff lacks. `--rules`
  notes the repository's written review rules that the change does not meet (tests, a changelog entry,
  `versionchanged`). `code-intel setup --review` installs review skills and read-only reviewer agents. See the Code
  review page, `docs/review.md`, and decisions 0030 to 0032.
- **By default, a model reviews the change over code-intel's facts, and code-intel checks what it says.** The model
  gets the diff and, for each changed symbol, its callers, callees and tests, each with an id it cites. A claim the
  graph contradicts moves to NOTES. A model of the other family (`--checker`) then checks each remaining issue. It
  can mark one disputed (quoting code), lower its severity or move it to BUGS ALREADY THERE, but never removes it.
  Severity comes from the evidence, not the model:
  - blocker: code-intel proved it (a call that no longer binds, or a test that passes at the base and fails at the
    head);
  - major: the issue cites a code-intel fact;
  - minor: anything else.

  `--backend` runs the model through the Anthropic API, the `claude` CLI (restricted mode, or as an agent with
  read-only tools) or the `codex` CLI (read-only sandbox). With no model available, the review stops with exit 2;
  it never falls back quietly to the checks alone. A changed file the graphs lack never stops a review. That is a
  file with a syntax error, with syntax newer than the grammar, or in a language whose grammar is not installed.
  The model reads it from its diff and text, and the review names it in `not_in_graph`. `--plain` is the same
  review without code-intel, the control for an evaluation. Two inputs are opt-in. `--docs-context` adds the
  project's own docs, and DESIGN NOTES. `--skills` adds short checklists for the kinds of code the change touches.
  See decisions 0097 and 0098.
- **Unit review, `code-intel review --units`.** It adds a review of one changed unit at a time to the review of the
  whole change: a changed or removed function or method, a class body's own lines, or a file's module-level lines.
  The units are cut from the diff and both sides' syntax trees. Each unit shows its diff and its whole new body.
  Within a 6,000-token budget it also shows the changed units one call away, its callers (with how they use the
  result), its callees and the tests that reach it, and it names what a cap leaves out. An `@overload` stub folds
  into its implementation, and defs that share a name are paired through the diff, so an implementation that is
  still there never reads as removed. The units' findings join the whole-change review's drafts, each place once,
  and go through its grounding and cross-check. `--units-only` reviews the units alone. Each finding then gets one
  verify call by the other model family, and is dropped only when that call says it is wrong and quotes code the
  checker was shown. `--dump-units` prints the units and calls no model. `--no-graph-context` is the control
  without the graph.
- **Another reviewer's findings, checked: `code-intel review --verify FILE`.** It reads any reviewer's JSON
  findings and runs the review's last two stages on them. Grounding drops a finding the graph contradicts, with the
  reason. Then the model family that did not write a finding checks it. That check flags a finding as disputed,
  pre-existing or unreachable, but never drops it.
- **Five review switches, off until measured.** They are built but off by default, because no one has measured yet
  whether they catch more real bugs or only add wrong comments:
  - `--peers`: what the changed lines rely on outside the diff, that is, the contracts of the functions they call,
    other calls of those functions, and other code that uses the same fields;
  - `--package-contracts`: the contracts of installed-package functions the change calls, read from the
    repository's site-packages and never imported;
  - `CODE_INTEL_REVIEW_ANCHOR=1`: the built-in prompt asks for the changed line that introduces each issue, apart
    from where it bites;
  - `CODE_INTEL_REVIEW_CHECK_FACTS=1`: each of code-intel's own check findings on an added or removed line is
    also a fact in the evidence block, right after the proofs, and an issue in the review JSON's `check_issues`,
    whatever its rank. `stats.check_facts` counts them;
  - `--flags-last`: code-intel's unproven check findings rank after every model issue. At most one stays among the
    ranked issues, and the rest are listed apart, unranked (`graph_flags`).
- **Always-fresh graphs.** Every build publishes a new graph revision atomically, keeps the three newest, and
  leaves the last one current when it fails. Running servers switch to a new revision on their next request.
  `code-intel status` reports how far the graph is behind HEAD and the commit-to-queryable times, and exits 4 when
  the graph is behind for longer than `--max-lag` (design decision 0040).
- **The shape of an area.** `code-intel overview TARGET` and the opt-in MCP tool `overview` describe a folder, a
  file or a community: its size, entry points, the symbols that do the work, what it depends on, what depends on
  it, and the packages it imports. Every line is counted from the graph, with no model and no network.
- **What changed lately.** `code-intel changes [TARGET] [--since POINT]` and the opt-in MCP tool `changes` list what
  changed in and around a symbol, file or folder (or, with no target, the repository) since a ref or a date (30 days
  by default): the commits that touched it (PRs and stated reasons by the `why` tool's rules, mechanical commits
  folded), the symbols changed with lines added and removed, counted on today's lines, and a symbol's callers and
  callees that changed too. It reads local git history only (design decision 0125).
- **TypeScript and JavaScript routes.** In a `--frontend` repository, three framework plug-ins turn each route into
  an `Endpoint` node linked to its handler, and mark the code the framework calls as alive: `express` (Express, Hono,
  Koa Router and Fastify, with mounts across files), `nestjs` (controllers, with the global prefix) and `nextjs` (the
  pages and app routers). On Express v5.1.0's examples, Nest v11.2.14's samples and next-learn, the plug-ins find all
  148 hand-listed routes and no others (`eval/score_routes.py`; the Frameworks page, `docs/frameworks.md`, and
  decision 0066).
- **Dead code in two tiers, and unused imports.** `code-intel dead` and the `dead_code` tool list what is confirmed
  dead (nothing refers to it, so it can be deleted on its own) apart from what is unreachable (only dead code refers
  to it, so it goes with that code), and count each tier in the headline. Python imports whose name is never read and
  that no other module takes from the file are listed too, with kind `Import`; `# noqa` imports, `ImportError`
  probes, `x as x` re-exports and package `__init__` files are left out (the Dead code page, `docs/dead-code.md`; the
  tiers are decision 0072).
- **Kotlin, at L1.** Classes, objects and companions, interfaces, enums, functions, extension functions, methods,
  constructors and constants become graph symbols on Java's model, so one query serves both JVM languages. Graded
  against scip-java 0.14.2's Kotlin indexer (`python -m eval.oracle.kotlin_scip`), definitions recall is 0.980 on okio
  3.18.2 and 0.983 on kotlinx.coroutines 1.11.0, at precision 0.983 and 0.992 (an `expect`/`actual` pair counted once).
  Calls are not traced yet. See `docs/kotlin.md` and design decision 0058.
- **Module pages say why each change was made.** The history on a `code-intel docs` page gives each change its PR,
  issues and the reason its message states, by the `why` tool's rules. Mechanical commits are left out, and the
  commit that added the module is named when the full history was read. Each cited commit is a `history` fact
  that `eval/docs_facts.py` grades against git (design decision 0090).
- **One file per design decision.** The decisions index table and the site nav are built from the records
  (`tools/docs_hooks.py`, a MkDocs hook). A record that extends, refines or supersedes an older one is named on the
  older record's page automatically.

- **`code-intel docs`: generated module documentation, no LLM.** One Markdown page per module (folder of source
  files) plus an index. Pages hold the purpose (docstring), files, entry points, public API, key types, most-called
  functions, a Mermaid call map, dependencies, test reach, dead code, change coupling, owners and recent commits,
  all cited as `path:line`. A `docs.json` sidecar lists every stated fact. The output is deterministic, and stale
  pages are removed. `--module`, `--include-tests`, `--no-git`, `--json`.
- **`eval/docs_facts.py`** grades the generated pages against independent oracles: the source (cited lines),
  `ast` (docstrings), `git ls-files` (file counts), Jedi (call-map edges) and coverage.py (test reach).
- **A docs site** (`mkdocs.yml`, `docs/`), built strict in CI (`.github/workflows/docs.yml`) and published to GitHub
  Pages from main. It covers quickstart, concepts, generated docs, configuration, frameworks, the intent layer,
  architecture and benchmarks. The CLI, MCP tool and language references, plus a code map of code-intel itself,
  are generated from the code by `tools/docs_gen.py`.
- **`eval/doc_numbers.py`** runs every scorer on pinned public repos and writes `docs/benchmarks.md` and the README's
  numbers block, with each number's command beside it.
- **Doc checks in the test suite** (`test_docs_site.py`): commands and flags shown in the docs must exist, links
  must resolve, the references must cover every command and tool, and the quickstart sequence must run.
- **Design decisions** (`docs/decisions/`): short records, one per decision, starting with Kuzu and the GraphStore seam, bm25s,
  resolution tiers, the Layer 1/2 split, the five-tool MCP surface, `calls_traced`, the dead-code bars,
  deterministic outputs, and full regeneration of generated docs instead of diff-scoped runs. Each gives the context, the decision, the alternatives that lost and the evidence, and a
  concept page links to it.
- **`code-intel docs --dry-run` / `--check`**: list the pages that would be added, changed or removed, writing
  nothing. `--check` exits 1 when the pages on disk are stale. With `--json`, `out_rel` turns page paths into
  repo-relative links.
- **A summary hook** for module pages: `generate_docs(..., summarizer=...)` puts a short paragraph, written from the
  page's own facts, under each module title. A summary is asked for only when the page's facts changed. A run
  without a summarizer keeps the old summary and marks it stale instead of deleting it, and a failing summarizer
  never blocks a page. The LLM-backed summarizer and its CLI flag come with the docs CI job.
- **`code-intel models list --json`**: the model dir, the configured model, and each supported model with its
  dimension and whether its weights are on disk. Every command now prints JSON (`--json` or `--format json`)
  or is listed, with the reason, in a test that fails on a new command without it
  (`pytest code_intel/tests/test_cli_touches.py`).

### Fixed
- **Rust: a review knows the versions you build with, also where git ignores `Cargo.lock`.** Many libraries leave theirs out of git, and a review
  took its files from git alone: it could not say what a type of another crate has, so calls that run the crate's own method stayed possible uses of yours, and calls that surely run yours were only possible ones, too.
  Now the `Cargo.lock` in your folder is read where git has none, for commits and for your open edits, where it has all that the `Cargo.toml` files under review ask for
  (the project's own packages, too), each crate from crates.io, no `[patch]` changes one, and cargo has the source here of each crate that a package names and each build needs.
  A review also sees now that an installed crate is gone after an edit elsewhere, with a `Cargo.lock` in git, too: one that updated its graph
  after an edit in another Rust file forgot which installed crates the calls that it kept were judged by, and the next review went on as if such a crate
  were still there.
- Callers and impact show where a function calls itself, separately from its callers. Sites confirms those calls at their source lines.
  Community grouping counts calls between distinct symbols.
- **Building a commit again gives the same reason why a method counts as used.** Where a class has two bases that each
  lead to another class outside the project, the reason (`may override a method of X`, or `overrides X.method`) could
  name the one or the other, by chance. Which methods count as used does not change.
- **Diff reviews skip JavaScript and TypeScript data files in test folders.** A file such as `tests/data/orders.ts` that only exports data built from literals and local constants no longer gets a test command. Named tests stay in the list. Helpers with functions also stay because a test runner can call those functions.
- Flask callers list a view's registered name in URL-building code under references.
- TypeScript and JavaScript builds and reviews now retain calls in long `else if` chains, deeply nested blocks, long sums and method chains that could previously stop a build or leave calls out of the graph.
- Rust caller reports no longer link a raw pointer call such as `p.is_null()` to a method on the value behind the pointer. An explicit `*p` still reaches that value.
- Automatic description checks no longer treat quoted examples as promises. Reviews with a model check whether the author limits the whole change to documentation. A `docs:` title alone no longer triggers a warning about code changes. Reviews without a model skip this scope check.
- **Python: after an update, every file that uses a class or a function gets the new links, not only the first one.**
  Give a base class a constructor that stores a value, or replace a shared `T = TypeVar("T")` by a class, in a file
  that the callers do not import themselves. Before, `code-intel callers` and `impact` could leave out some of these
  callers until their own files were edited or the graph was built anew. A whole build could lose links, too: what
  `def find(kind: T) -> T` gives back was read with the imports of the function that called it first, so one caller
  that imports another `T` itself could take the links from all of them. The first build after this change builds the
  whole graph once.
- Rust callers and impact now find more calls on values returned by generic functions and methods. For example, after
  `let Some(item) = input.downcast::<dyn Child>() else { return };`, a call to `item.title()` can reach the trait that declares it.
- **Rust: a trait of your project for a type of `web-sys` no longer slows the build down.** That crate has a module for each of its 1,700 types, and its list of
  `pub use` was read again for each of them, each time you named another type. It is read once now.
- JavaScript graphs follow calls through a file's own CommonJS exports and add targets proved by calls on another receiver while retaining the export's existing targets for callers outside the project.
  Guards that leave a known constructor in place no longer report an unreachable replacement as a call target.
- Rust analysis follows calls on elements of a standard `vec!` when their type is known.
- Rust glob imports prefer a visible function when a macro-generated private function has the same name.
- **Codex review names the tool server that failed to start.** A long startup warning and transport error could hide the server name.
- A review stopped by a safety check now says there is no review, even when the model returned an empty list of issues before the stop.
- Rust glob imports inside functions resolve calls and constant reads to items the function can see.
- After an unrelated Rust edit, an update can now see when an installed crate used by an unchanged file
  disappears or finishes installing, including when switching Cargo homes. This keeps calls to trait methods in sync with a fresh build.
- Suggested tests in change reports include Python files with collectable tests, including tests inherited from another class. The report uses the pytest settings from the revision being reviewed, so scripts with test-like names no longer appear as pytest commands.
- **TypeScript review no longer reports a missing override when a library parent still supplies the method.** Review checks the inherited declaration on each side of the change.
- Review points to TypeScript classes that break when an interface adds a required member, including classes inside namespaces and contracts reached through aliases or library declarations.
- TypeScript member-removal reviews use the receiver at each access after its guards and assignments. An unresolved guard only makes the access it affects tentative.
- TypeScript callers include methods reached through the parts of a loop's item, such as the key and the value of a Map entry or the places of a tuple.
  Objects given to an overloaded API keep their field writes where all overloads share the field's declaration.
- Reviews ask the reader whether the description limits the whole change to tests. A contradiction needs the author’s words and a changed line outside tests. Reviews without a model skip this check.
- **Rust: a build ends also where a crate that you use has modules that hand each other on.** With `opendal`, a trait of your project for one of its types was
  enough, `impl Named for opendal::services::Azblob`: `code-intel build` did not end, for it followed each way through the crate's `pub use …::*` anew.
- Calls to handlers created by mapping over a list of TypeScript builders link to the possible handler bodies.
  A function taken from a returned object keeps the types from its defining file.
- **Rust: an update keeps what the rules of your macros name.** After `code-intel build --incremental` the link from a macro to a constant in its rules was gone
  as soon as you changed a function beside that macro, and a constant or a type that you added later was not found for a macro that already named it. Only a
  whole build had these links. They are there after an update now; a graph that you have is built once anew.
- `code-intel build` traces Go calls through local factories and interface assertions, including factories selected from struct tables.
- A function that another TypeScript or JavaScript file gives out in a list, and that a loop over the list calls
  (`for..of`, `forEach`, `map`), is linked to the class that it names there, also where the caller's file has a class of
  the same name.
- Pull request comments combine checks that identify the same broken occurrence and keep the exact place, signature change, and fix. Distinct calls on the same line are counted separately.
- Building the same source again gives the same graph, including when several JavaScript names share one function.
- Reviews report a reverted fix when the original change is reversed at the same place in the code. Reusing the same code elsewhere no longer triggers that finding.
- Impact and pull-request reports name the exact unchanged lines that a new part of a type breaks: a Rust struct literal without the new field, a Rust `match` on the enum without the new variant, and a Go literal that gives its values by position. This release builds each stored graph whole once more to record those places.
- Python calls through an import beside a script in a hidden directory now link to that module. For example, `callers` can trace a GitHub workflow helper back to a script in `.github/scripts`.
- **`code-intel pr` no longer says a call will break when a property returns a function.** It also recognizes when a decorator in the project keeps a property readable after a change.
- A stored graph with a file that was cut off, written over or removed is mended by the first question after it, and by
  `code-intel build --incremental`. Until now questions failed, or missed callers without a word, and the build said that the graph is
  current. Each build keeps the digests of its files beside them (`sums.json`). A graph from an earlier version is current until its next build.
- Python diff impact checks calls to a saved method using the receiver from its assignment, including calls that pass the instance explicitly.
- Updates keep Python files and their links under `frontend/`, including when `--frontend` points elsewhere. A build no longer counts a Python call in that folder a second time as TypeScript.
- When you edit TypeScript or JavaScript in your repository, the update now traces calls directly in the graph at the files’ own paths.
- **The test commands that a report suggests run the tests they name.** This covers test scripts of several steps, tests in a nested
  package, Go build tags, Cargo test targets and features, and a pull request that changes a test alone.
- A review no longer flags a new function as possibly unused when its caller makes a definite call
  and then another call that only looks like a match. The order of the calls no longer matters.
- Reviews name the callers of unreachable code and link to their call sites.
- Graph builds do less work on JavaScript files that initialize many CommonJS exports in one assignment chain or combine many objects with spread.
- Repeated JavaScript graph builds keep the same calls and references when an object is exported under multiple names.
- JavaScript and TypeScript callers, impact, trace, and test selection follow CommonJS exports to their implementations, including classes, object methods, and re-exports.
- JavaScript callers and impact find functions installed on object and prototype members, including CommonJS exports.
- C and C++ builds spend less time checking macro names in projects with many headers.
- Building a C or C++ project with many macros in its headers no longer rebuilds a search pattern for every macro body.
- Review keeps both roles when a single line reads and writes a field, so an increment appears when the review looks for other writers and when it looks for readers.
- After a TypeScript or JavaScript edit, a question no longer copies the whole TypeScript graph just to check which files belong to the project.
- Dead-code reports describe the symbol's export mark, including exports that no package exposes.
- `code-intel build` finishes on C and C++ projects with large generated tables and still finds callbacks named only in those tables.
- Review cleanup tests now wake when a stop reaches another thread during worker startup or snapshot creation.
- **Rust: a name that is another type under another `cfg` leads to each of them.** Of `type Job = ..;`, `use other::Job;` and `struct Job`, each under a `cfg`
  of its own, the first type alone was seen: calls to the others had no link, their methods could look unused, and a method could be taken for one of the wrong
  type. The same call now has the same links in each file, too, whichever was read first. Each stored graph is built once more.
- TypeScript and JavaScript callers and impact find functions held by `let` and `var`, including functions assigned after declaration. Trace follows an assigned function body from the code that installs it.
- Python callers and impact follow checked receiver types through assignments, conditional paths, loops, and class patterns.
- Python callers and impact connect a subclass declaration to the inherited initialization hook it runs.
- Python callers and impact show the Click options and arguments that register a custom parameter converter.
- Python graph tests now catch unregistered call-resolution tiers before they can break `code-intel check`.
- Python callers and impact explain when the language or standard library may invoke a documented data-model hook, including hooks installed through a class namespace.
- In a partial clone, `why` and `changes SYMBOL` fetch missing versions of a file together using your Git connection settings.
  If the remote refuses the request or fails to reply, the answer explains what happened.
- Python callers and impact show which registered classes or functions could run when code calls an entry from an imported dictionary.
- `build --enrich` reads a file's comment history once and keeps each comment with its source line, including in edited files.
  A non-UTF-8 author or source line no longer stops the remaining files.
- `code-intel pr --post` keeps the finished report in the job summary and `--output` file when GitHub cannot return the previous report.
  The job now reports connection failures and HTTP rate limits without repeating a write whose reply was lost.
- Python callers and change impact now show which subclass hooks a context manager may invoke through a declared base type.
- Python callers and impact link formatting and printing expressions to the object methods they run. String joins show calls from explicit conversions that produce their input.
- Python callers and impact show where a with or async with statement calls a context manager's entry and exit methods.
- Claude Code gets callers from the graph when it searches with `rg`, `grep` or `git grep` in Bash. If you installed the Grep hook earlier, run `code-intel setup --agents claude --grep-hook --no-mcp` again in the project.
- The nightly tests on macOS finish again. They run on five Macs, since the suite no longer fitted into the time limit of one.
- `callers` and `impact` find a TypeScript constant that is exported below its declaration, as in `const api = make()` followed by `export { api }` or `export default api`. Before, they said that there is no such symbol.
- Callers and impact identify framework entries and show where an exported TypeScript object makes a member available.
  Storybook results point to the matching story configuration, and members of anonymous default object exports can be queried directly.
- Callers, impact and sites omit discard expressions from the uses of unnamed Go declarations and Rust constants.
  Go preserves the calls and constant reads inside blank declarations for dead-code analysis.
- **A review by Codex on a Mac can no longer fail because one of its Git programs is just ending.** macOS refuses to stop a program that is ending: the
  review then ended with an error, or, while another of its Git programs still ran, waited for it: for 16 minutes, after which its answer was lost, or for
  5 seconds after Ctrl-C. A temporary folder could stay behind. A real refusal is still told, once the others have been ended.
- A graph of a review that was made without the search for unused code says so also where the other side of the same review starts from it, and is
  completed for whoever asks for a whole one. Every command asks for both sides in the same way, so no review was wrong.
- TypeScript reviews check known subtypes first after a member is removed, so they can start sooner when a linked subtype still provides it.
- Repeat reviews avoid copying an entire commit when Git converts the line endings or encoding of a few files.
  Existing cached review graphs are rebuilt once.
- Agent review JSON still reports deleted Go constants and variables that other files use, even after the same finding has appeared in the agent’s leads.
- Reviews that recheck removed TypeScript members reuse cached graphs and read files directly from each revision, reducing the wait before the agent starts.
- **After an edit, calls through a Python name that several files hand on lead where a full build has them.** With `try: from a import x`,
  `except ImportError: from b import x`, where `a` itself takes `x` from another module, calls through `x` could be gone after an edit of a file near
  it. They could also stay at the old place: when the edit was made several files away, or when `a` was edited together with the file that it takes `x`
  from. And files that saw nothing new were read again. Each graph is built anew once.
- **A review by Codex that you read in the terminal ends when the model is through.** Since the JSON has what code-intel's own checks find, every such
  review ran them beside the model and waited for them to their end, though the text shows nothing of them. They run for `--format json` and `--out` alone now.
- Large reviews count common removed names without keeping every matching line, so they can report exact counts with less work.
- Large reviews search settings faster by looking for names the review uses, counting family evidence by block, and batching related-type searches.
- Review reports when a TypeScript class lacks a newly required member after the old member is removed, or keeps an explicit override after every base loses the member. The finding names the missing member and points to the class or override.
- Large projects spend less time checking which symbols settings files and Next.js keep alive and finding Next.js routes.
- Python reviews stop reporting a newly written raise as a new exception. Inlining a helper's raise no longer produces that claim in findings or model context.
- **In a very large project an agent of a review by Codex gets each answer that it asked for, also one that takes long.** After 50 seconds it heard
  that there is no answer yet, and worked on without the list of what the change alters, though that was ready soon after. What was not ready in
  time comes with its next answer now. The review took such an answer for given: it was counted against what the agent may read, nobody was told that
  the agent had worked without it, and the result could be used again as a whole review. If no later answer brings it, the review says so now.
- **In a very large project a review by Codex gets to hear in time what the change alters.** `changes()`, which tells the agents who uses each thing
  that is altered or gone, went through the whole code graph, however small the change, and in some very large projects the answer came after the 50
  seconds that Codex waits for it. It looks at what the change touches now.
- Python reviews no longer claim that an exception has stopped reaching callers when its raise disappears from a function body. Moving a raise into a helper no longer produces a false warning about the caller's exception handler.
- **Review reports a use of a removed TypeScript field, not only of a method.** When a class, interface or type loses or renames a member and a line still uses it, that line gets an error, also in a file that the change does not touch. Where the type of the object cannot be followed, it stays a warning.
- **`code-intel review --units-only` no longer passes a change in another language than Python, a configuration, or what is past the 40th changed function, without a model having
  read it.** It asks about changed Python functions one by one, 40 at most. For a change in TypeScript, Go or Rust alone it asked nobody, said "No issues found" and ended with
  exit 0. Now the model is asked about the whole change, too, where the units leave something out: two more questions by default, and more for a very large change, besides the checks of
  what it finds, and one that says which findings are the same bug. Python tests, comments, prose (`.md`, `.rst`, `.adoc`) and lock files ask nothing more beside changed Python functions;
  a change of these alone is read whole. With `--no-graph-context` nothing else is asked, so there it says `incomplete` and ends with exit 2.
- **A Python file in an old encoding no longer ends the build of the whole project.** Where a file declares latin-1, Shift JIS or another encoding and has a letter such as `ü` in a name,
  the build could end with an IndexError, or names and places in that file were wrong. Builds, updates and reviews now read it as Python does. When a change removes a function with such a
  letter in its name, a review can still miss a use of it in a file with an old encoding.
- **A review no longer writes a service's own error message into the report.** Where one of several questions to a model failed and the review went on, its text, markdown and JSON had the
  message as it came: it can hold a piece of a key, the name of your organization or an inner address, and a report is posted. So it was with `--draws 2`, `--units`, the fixes of `--quick`,
  the checks, and the default review where Codex ended early. Now the report says that an answer is missing, and the error output has the reason. What a safety check says still stands in the report.
- **A review can end while a graph lookup is still computing.** It keeps the model's
  findings and says which lookups were unfinished. Git processes and scratch folders
  from the lookup are cleaned up before exit.
- **A `code-intel review` that is stopped no longer leaves a model running.** When a CI job with `--draws 2`, `--units` or `--backend claude` was cancelled, the programs that it had
  asked went on, on your account, and their temporary folders stayed. After Ctrl-C the review could wait until every answer was there. Now they end with the review, a question to the
  Anthropic API is given up, and nothing new is asked. The review by Codex as an agent ended its model already; it no longer
  leaves the file with your description of the change behind.
- **A large Python project gets its first graph in less time, where one package gives many names or one file has many functions.** The folder of a package
  was listed again for each name that is imported from it, a file was hashed again for each function in it, and a long table was copied again for each
  text in it. Each is done once now.
- **After a small edit in a large Python project the update finds who sees the edit, and comes to an end.** All readers of a file were gone through
  again for each name that it hands on, and in a project of more than 6,000 files the update of three edited files had not ended when it was stopped.
  Each reader is asked about a name once now.
- **The calls of a long chain are followed in TypeScript and JavaScript, `query.where("a").limit(2)...execute()`.** The calls far
  behind in a chain, from the 14th on and with `x[0]`, `x!` or `await` between them sooner, were not linked, so `callers`, `impact` and a review did not
  name the code that makes them. Now they are, in a chain of up to about 199 calls. And a build no longer ends with a `RecursionError` where some forty
  functions each hand on what the next one gives, `const one = next(); return one`.
- **Stopping a review wakes it while it waits for Codex or the final checks.**
  A stop delivered to another thread could leave the review waiting for that work to finish.
- Review, PR reports and diff impact treat remaining uses of a deleted file that the reviewed head ignores as unclear. They still report the use so reviewers can check whether the source is generated.
  Review reports a broken use of a TypeScript or JavaScript constant when it can trace it to the deleted source. A matching declaration makes the use unclear.
- **Stopping a review by Codex ends it within a few seconds and leaves nothing behind.**
  A search in git's history that had begun kept it alive until it was killed after five seconds,
  and its temporary folders stayed.
- **A review that OpenAI's safety check ends says that the change has no review, and what to do.** It said "No issues found in what was read; the review is incomplete" and "code-intel checks only (no model)", and passed on "try rephrasing
  your request" for a question that was not the user's; `--quick` and `--plain` printed nothing at all, not even with `--format json`. Now the headline is "This change has no review", and below it stand that OpenAI's safety check, or that of the service
  in your Codex config, ended the run, that a second run can go through, or Claude can read the change where it is installed or has a key, and the words that Codex passes on. Text, Markdown and JSON say the same. The headline is the same where the model gave no answer for
  another reason; with `--quick`, `--plain` and Claude what the service said of it stays on stderr, for it can hold a piece of a key. A file of `--out` is written then, too, in place of an older one. Still `incomplete`, still exit 2, and what was handed in before the end is still shown. Where a review goes on without the stopped call, such as one of the two answers of `--quick`, its note gives the whole reason. In the JSON, `problems` says "the model gave no answer: ..." and no longer "so nobody has read this change".
- **A review by Codex with the code graph gets the places that used a constant which the change takes away, also in TypeScript, JavaScript and Rust and beside others of its name.** The graph of before the change has a link from nearly each of them, and the review looked for such uses in Python and Go alone.
  The agent got the lines that have the name in their place, and where two or more other things have it only where those are. The answer says "still use" only where the names in the code show it: elsewhere
  an object, a declaration file, a crate or a macro can give the name now.
- Rust projects with comments inside an attribute can build their graph and run reviews.
- **`--min-severity`, `--max-findings`, `--flags-last`, `--rules-off` and `--context` no longer take the agent away from a review by Codex**, and neither does any other option but `--model` that is typed at its default (for `--draws` that is 1 here, for `--checker` none). Each of them gave the review without the agent, and nothing said so.
  An option that asks for another review, such as `--reach`, `--draws 2` or `--fail-on major`, still gives it, and with a codex login a line on stderr names the option. With `--rules-off` the agent does not get that rule's findings to check, and can still find the same in the graph.
- **`code-intel review --fail-on high` with Codex ends with 1 where code-intel's own checks prove an error and the agent gave no answer to it.** The error stood in a note, "noticed by the graph, not checked", and the command ended with 0. A line on stderr names it. An error that the agent took back with a line of the project does not count, as before.
- **The JSON of a review by Codex with the code graph has what code-intel's own checks found.** `findings`, `changed_symbols`, `tests_to_run`, `units` and `facts` were empty and `summary.verdict` said `no-blocking-findings`, also where the graph was certain of an error.
  Where there is no graph, as with `--quick`, they are absent now, and a note says so, for it is not known what the checks would find.
- **Who builds a dataclass or a named tuple is no longer said to break when the same change corrects the call.** A field goes, or stands in another order, and `Clock(5, None, 7)` becomes `Clock(5, 7)`: `pr` and `diff-impact` counted that
  caller under "will break" all the same. That a value goes to another field is now said only of a call that the change did not write, and the reason says so ("what it gives for `b` goes to `c` now") in place of "refused". A call that Python
  took before and refuses now is told as before, whoever wrote it.
- **`code-intel review --help` says what a review does today.** It said that Codex reads the files itself and is asked once, and that every review checks each issue against the graph and names a fix. A review by Codex with the code graph is an agent that
  searches it; its issues are shown as it says them, and it is asked for no fix. The help names the options that keep the agent; any other one takes it away, also a harmless one such as `--min-severity`. What `--checker`, `--min-severity`, `--max-findings`, `--max-issues`, `--draws`, `--fail-on`, `--units` and others do is said as it is, too.
- **A review by Codex ends at once again where no file of the change can be read**, such as one long generated file: it had built both code graphs before it said so. It says again before the answer in how many parts a long change is read, and below
  the issues how often the model was asked. And what the graph noticed is in the JSON where the note about it says (`stats.with_graph.leads`), also where the model gave no answer.
- **A review by Codex gets far more of the lines that used a constant which the change takes away, in TypeScript and Rust too.** The graph of before the change has a link from each of these users; the review did not ask for them in TypeScript and Rust. When the agent asked who used it, it
  was shown at most 60 lines with the name, and which files have the rest. It gets up to 20,000 characters of these lines now, as for a function that is gone, and so for a field or a key whose name nothing else has; above that lines of
  as many files as fit, and how to get the rest.
- **A bug that `code-intel review` with Codex finds in code that only moved is an issue again.** Where its line had the number of a line that your change deletes, it was taken for a question about the deleted line and stood in a note. Now a number is of
  the new file wherever that file has such a line; a line of the old file is told by its mark, `b12`, or by the function that the model names.
- **A question to the code graph that takes long no longer ends all tools of a `code-intel review` with Codex.** Codex gives a call 60 seconds. One that took longer held up those beside it, and could leave the rest of the review without
  the graph. Now each waits for itself, and after 50 seconds the model hears that there is no answer yet and goes on.
- **A review with the graph gets the lines that it asks for by number.** One long answer could take all the room, and the next question, for the very lines that decide, was refused. Now they come whole, up to
  200 of a place and 1,000 characters of a line, also as they were before the change (`shop/cart.py:b12-40`), and they count in what a review may read: when that is used up, one more round of questions gets answers, the lines whole and all else as far as
  there is room, and then it writes. Codex also cut the middle out of a long answer: where a script of the model asked for sixteen places at once, code-intel gave 1,408 lines and 578 reached the model. Now it hands on the
  whole of an answer, and the question tells the model the line with which a script of its own gets it whole, too. Where something had no room, the answer says so. And of a path like
  `shop/none.py` the review is told when there is no such file, and by `context` and `callers` how to read it when it was there only before the change. Before, it got lines from all over the project that have the file's ending in them.
- **A review by Codex costs what it says.** Codex 0.180 offers the model tools to start agents of its own, and the review left them on. Codex tells what the first agent used and nothing of the others, so the price under
  a review could be too low, and the limit of what a review may cost did not see them. They are off now in every call of Codex that a review makes.
- **A review by Codex no longer waits 15 minutes for nothing.** When Codex took more than two seconds to read its question, as on a busy machine, it got only the beginning of it and waited for the rest, which never came. That
  step of the review ended after 900 seconds without an answer; where it was the first one, there was no review at all. Now the whole question lies ready before Codex starts.
- **A review with the graph tells of as many questions as it kept.** One that was still being answered when the model had ended could be counted besides, so now and then a review said that a question was
  left open where none was.
- **`code-intel pr` and the other commands that hand something on work again where the temp folder lies behind a link, as on a Mac.** With an edit
  that you hide from git in a project of several `[[repos]]`, or one built with `--frontend`, they ended with "would be read as it stands on the disk".
- **A test of what Codex can learn about your files no longer fails with codex 0.180.** It knew a refusal by one word, which that version says in others. It asks now what a script has said of its
  answers, and a second script shows that this can be read. Nothing changes in how code-intel behaves.
- **`diff-impact`, `pr` and `review` name the Python code that still uses a constant or a variable you take away.** Rename `LIMIT` in `shop/rates.py`, and
  `from shop.rates import LIMIT` in another file fails when it is loaded. For a function that was said; for a value the answer was only "code outside
  every function and class changed; what reads it is not followed". Now each place is named, also where the package or a star import gives the name on.
- **`diff-impact`, `pr` and `review` name the Go code that still uses a constant or a variable you take away.** Rename `Limit` in `money/money.go`, and
  `money.Limit` in another file compiles no more. For a function that was said; for a value the answer was only "code outside every function and
  class changed; what reads it is not followed". Now each line is named, with the systems that lose it where others keep it. In a review each name
  that a file has no more is told by itself, also one that it only passed on: until now the second one stood below the title of the first.
- **TypeScript strings such as inline SVG no longer break review and pull request reports.** The graph checks for a valid
  path shape before consulting TypeScript output settings, so text no longer becomes a saved filesystem lookup.
- **A review can look up the places of a name that the change deletes.** Where a deleted function or constant is still used in more than 150 lines, the
  model is told the first 150 and where to ask for the rest. It asked, and got the first 60 lines that have the word in them, for no graph has a link to
  what is gone. Now it gets the places that the review itself had found, as many as one answer holds and the others counted by file, then the other lines
  that have the name, and where something else of that name is still there.
- **Pull request and prepush JSON distinguish failed checks from an empty result.** When the checks fail, `checks.error`
  explains why and `findings` is absent. A script that indexes `report["findings"]` directly gets a `KeyError` in this case.
- **A TypeScript project is built whose request options hold an imported value of type `any`, `unknown`, `object` or of a package's type.** The build
  ended with "'NoneType' object has no attribute 'type'", and the project had no graph.
- **A review test no longer fails by chance on a slow machine.** The test of a review that waits for a program at work gave that program a fixed
  time between its steps. It says one step at each look at the test's clock now. Nothing changes in how code-intel behaves.
- **A TypeScript type that is written with its module, `import("./shop").Shop`, is that type.** `callers` and `impact` name the calls on a value of it, as after
  `import type { Shop } from "./shop"`. Behind `import("./shop").Shop[]`, `import("./shop").Page<Shop>` or `keyof import("./shop").Shop` the whole declaration
  was missing. Existing graphs are rebuilt once.
- **A review blames only the Go values that lack the method which an interface asks for now.** In `[]Rule{Size{}, Color{}, Weight{}}` with one of them forgotten, each of the three lines was
  called a break, with the name of the forgotten type.
- **Rust: `Arc::new(..)` is not a call of a method that the project has for `Arc`.** Where a trait of the project gives a type of another crate a method
  that this type has itself, Rust runs the type's own. In sccache each of 184 `Arc::new(..)` was among the callers of
  `<Arc as CommandCreatorSync>::new`, for certain. What std's types have comes from a list that is written from the toolchain. What another crate's
  types have is read from its source where cargo has it on this machine. Where it is not there, such a link is a possible one.
- **`diff-impact`, `pr`, and `prepush` read diffs that contain text in other encodings.** They also keep the line numbers Git reports when a changed line contains a carriage return or a Unicode line separator.
- **A TypeScript interface has the members of a generic one that it extends.** After `interface Loose extends Base<string> {}`, a call of a method and a read of
  a field that Base declares had no link; now "who calls `Base.run`?" and "who reads `Base.id`?" know it, also through several such interfaces, and where
  only a part of it is taken: `extends Omit<Base<string>, "id">`, `Pick<...>`, `Partial<...>` or a name for one. Existing graphs are rebuilt once.
- **Go: a call on a value out of a list has its link, also where a name stands in the brackets.** `grid[p.x][p.y].Draw()` and `handlers[n](c).Close()` had none, nor had what is handed to
  such a function: the grammar takes the brackets for type arguments, as in `Box[T]`, and the type of the value was lost with all that stands behind it.
- **A changed type of a Python parameter is told to who gives it.** `NoSuchOption(name, possibilities=None)` that takes an `Iterable[str]` where it
  took a `Sequence[str]` told every caller "its type of a parameter changed", also `NoSuchOption(name)`. Now a call is told that gives the parameter,
  by its place or by its name, or may with `*args` or `**more`; and every call, as before, where the default or the body is another one, too, since one
  that leaves the parameter out can get something else. This is about a type that does not take all that it took. One that does is told to nobody who
  calls the function, also beside another default or body: `str` to `str | None`, `list[int]` to `Iterable[int]`, no annotation any more. `list[int]` to
  `list[int | None]` is still told, since the function can put a `None` into the list of who calls it, and so is a class of the project, whose bases
  are not read here.
- **`diff-impact` and the pull-request comment are faster where a class lost one of its bases.** What that base had brought was read from the
  file again for each caller of the class. It is read once.
- Keep Python source warnings, such as invalid escape sequences, off stderr when answering graph queries or reviewing a change. Project syntax errors still reach the code that handles them.
- **TypeScript: who reads a field is known also where its type is a part of another one.** With `type Text = Base & Readonly<{ kind: "text" }>` and
  `type Label = { box: string } & Text`, `label.kind` had no link to the field, nor had `item.id` of `type Ordered<T> = T & { index: string }`, `item: Ordered<Item>`.
  A field that each value of a type has is certain, one of several is possible, and what `Omit` or `Pick` leaves out is no use any more. Existing graphs are rebuilt once.
- TypeScript dead-code analysis and caller lookup follow the current symbols in a file’s resolved imports. Incremental updates can change a default export from a function to a component or back without misreporting an imported symbol as unused.
- **`diff-impact`, `pr` and `review` no longer end with an error when you delete a Python function whose name a file sets on another module.** With
  `rate` gone from `shop/tax.py` and still called, a line such as `other.rate = fake`, as tests write it, ended the command with "ValueError: not
  enough values to unpack". Now the calls that break are named.
- **A TypeScript function whose parameters only have other names is no change for who calls it.** `days(dateLeft, dateRight)` that becomes
  `days(laterDate, earlierDate)` told every caller "what this call gives for `dateLeft` goes to `laterDate` now". So did a name that stands in a
  type (`a is Row`, `keyof typeof row`), in a callback or in a tuple, and a type parameter more or less that this call does not meet (`<T>(x: T): T`
  to `<T, R = T>(x: T): R`, or to `<T, C>(x: T, options?: Opt<C>): T`). Two parameters that change places are still told, and so is a class that implements such an interface. A call that
  writes more or fewer type arguments than the function takes now is told as one that breaks. Other names say nothing in Go, Rust, Java and C
  either.
- `review` and `pr` call a line an error for a removed name only where the line means it. Before, another use of the same word in the same function
  could be called broken, such as `flag.FlagSet.Uint64` for a removed `Context.Uint64`. A line that only may use the name is a warning.
- Rust: `b"GET"` is read as the bytes that it is, and no more as a text. `Method::from(b"GET")` was linked, for certain, to `From<&str>` where the
  type also has a `From<&[u8; N]>`. In the same way `c"GET"` is a `&CStr`, and `list[1..]` is a part of the list and none of its elements.
- **An update follows a module that is loaded behind a comment.** `export const load = () => import(/* webpackChunkName: "till" */ "./shop")` in one
  file, `(await load()).open()` in another: when `open` was taken out of `shop.ts` and came back, or was new there, an update of the graph did not link
  the call again; a whole build did. The same held for `require` and for a comment on a line of its own.
- **Go: a program's own packages are no public API.** A review of a change to `gh` or `golangci-lint` warned of each exported name that changed, as if others imported it. A
  module that has a program and nowhere offers itself as a library promises only the packages that its texts or examples show by their import path, as `ollama/api`. A
  library that also ships a command is told of as before.
- Review keeps errors on remaining calls of methods replaced by plain literals when the target is still known. It lists uses of other replacements at the field.
- **Rust: who uses a value that stands in another crate's wrapper.** With `context: web::Data<App>`, `State<App>` or a static `Lazy<App>`, what is
  called on it had no link, so `callers` could say "0 callers" of a method that every handler uses. Such a call, a field of the value and what goes on
  from there are named now, as possible (0.6): nobody reads the other crate, and it can have a method of that name itself.
- `impact` and `callers` answer for a workspace with same-named imports in more than one repository.
- **Python: an object of a class that is written inside a function is as sure as any other.** Where that class, or one above it, has a `__call__` with a decorator of the project, `each = Inner()` and then `each.go()` was
  only possible in `callers` and `impact`.
- **Go: `diff-impact` no longer says "will break" of two places that go on compiling when an interface gets a method.** `append(all, more...)` hands over a list, and none of its
  elements, also where the list has a type with a name (`type shelf []Store`). And a type that embeds the interface has its methods without export, whatever field or method
  of that name it has itself, as `tracer` in opentelemetry-go: names without export of two packages are two names.
- **`impact` and `callers` name each line that hands a function on, whatever other lines there are.** After `const up = new Upload()`, the line
  `up.pipe(res)` was left out as soon as another file had a line such as `{ upload: Upload }`. And a project's own function called `isinstance`,
  `issubclass` or `callable` is no longer taken for Python's.
- **A field with the name of its type is not taken for an embedded one.** With `class Page: Item: Item`, `callers`, `impact` and `context` of
  `Page.id` answered with the users of `Item.id` and said that `Page` has it from there. Only Go embeds, and there only a field without a name
  of its own. Existing graphs are rebuilt once.
- **A Python method that becomes `name = staticmethod(other)` is not gone.** `@staticmethod def default(server)` that is written as
  `def on_starting(server)` and `default = staticmethod(on_starting)` gives the class the same `default`. `review` said "`default` was renamed" and
  named whoever uses it. The same holds for `classmethod`. A function that is called in another way is told as before.
- **`impact` and `callers` say of fewer lines that they hand a function on.** `x === price`, `isinstance(x, Cart)`, `except PriceError:`, `if (price)`,
  and `priceMock.mockReset()` were named as lines from which somebody can run it without naming it, so an agent opened them and the answer was not
  whole. They are uses now, no more; the function around each is among the users as before. `const { price } = shop` is one where the lines below only
  call `price`. Every line that proves nothing of the kind stays, and `price.bind(null, 1)` is new there.
- **`diff-impact` no longer ends with an error where a function that took nothing takes a parameter now and a call gives one already.** `list()` became
  `list(n: number)`, and `list(1)` stood in another file: `IndexError`, and no answer at all. A call in JavaScript that gave more than the function
  took is told as "may not fit": the argument had no parameter before, and has one now.
- **`diff-impact` and the pull request comment say who breaks also where a script, a test or a page uses, at the top of its file, a function,
  class or type that you deleted.** `price(1)` outside of every function, `export const three = price(3)`, and an import of `price` that
  nothing else in the file goes with are told under "will break" with their line, and `--fail-on will-break-outside` fails for them. Before,
  `diff-impact` had such a file under "removed, but still referenced" alone, and that check passed. Python, Go, and TypeScript and JavaScript
  with `import`.
- **A project with its pages in a folder `frontend/` at its top gets the same routes for its requests as with any other name of the folder.**
  Where a class sends them, `new Api().get("/items/7")`, and its base address comes from a class that extends it or is set from outside
  (`api.base = "/v2"`), the request was linked to the wrong route, as if it were certain, or kept the old one after an edit. Through an
  interface it had no route. A file in that folder and one of the same name at the top were taken for each other, so a page lost its route or
  got that of the other. The folder no longer counts as an app because of its name: where a server in it and one at the top have the same
  route, both are possible, unless the folder has a `package.json`.
- **`review` no longer takes the import of a module for a use of a function of the same name.** `from app import rate` loads `app/rate.py`. When the
  function `rate` in it went and a file used something else of the module, `rate.OLD`, the review warned that the file still uses `rate`.
- **A TypeScript type that only has another name is no change for who calls the function.** `wrap(id: string)` that becomes `wrap(id: Id)` with
  `type Id = string` told every caller "the type of `id` changed", and an alias in the result "its return type changed". The two are read as
  types now, through aliases, what is given to their parameters and, for a parameter, interfaces, also from another file. What changed in the
  type itself is listed there, not at each function that names it. The same for an object that gets a key which can be left out, with a comment
  above it: the comment was taken for a key that has to be there.
- **Go: `diff-impact` and `code-intel pr` say who breaks when a function or a type goes.** `diff-impact` told each line that has the word as "unclear", also one with a
  name of its own. Now a line that uses it is among the places that break, in its package and in others, in tests, and under another name of the import; where only some
  builds lose it, the line says which: `main.go:5 on windows`. A line that goes on working, as through an alias, is not told, and one that may read another copy of the
  package, as another module of the repository that asks for a published version, is unclear. `--fail-on removed-referenced` counts these lines of Go as well.
- **`review` no longer says that a call on another type misses a Rust method that is gone.** `impl ToString for Part` went, and `review` named every
  `x.to_string()` in the files that take the module, of texts and numbers too. The graph says now of a call without a link what it is made on, and `review`
  leaves out the calls whose type is known, was the same before, and has no part in it that lost the method. `diff-impact` names them as before, as unclear.
  A method that a `#[derive(..)]` gives in place of an `impl`, as clippy asks for `Default`, is not gone either.
- **A Go declaration that says the same in other words is no change for who calls the function.** `func Add(x interface{})` that becomes
  `func Add(x any)`, `[]byte` for `[]uint8`, `os.FileMode` for `fs.FileMode`, another name for a parameter, results that lose their
  names: `diff-impact` and `pr` listed every caller under "may not fit" for that. The types are read now, each as its own side of the diff
  declares the names in it, in a parameter, a result, a bound, a field and an alias. Parameters that change places among the same types are
  told in words, because the compiler takes the old call: "`from` and `to` have changed places, both are `string`: the compiler does not see it".
- **A review says "No code reads `KEY` any more" only where the word is gone from all code.** It knew a few ways to read a setting, `settings.key`
  or `os.environ["KEY"]`, and took every other one for none: a project with twelve readers of `cfg.keepalive` that lost one was told that no code
  reads it. The word is looked up in every file of code now, in any language, and in `${KEY}` of a compose file; tests count on neither side.
  Two warnings that were wrong nearly always are gone: "is renamed to", where two keys had only changed places, and "defaults to … but to …
  elsewhere". Where a changed key is read, set and documented is still listed.
- **Go: a type of another module is no longer taken for one of the standard library.** `log.Logger` of `github.com/go-kit/log` was read as Go's own
  `log.Logger`, a struct, wherever the source of that module is not on the machine, and a review said "no longer match its signature" of calls that
  hand over `nil`. A package of another module is known by its import path now, and a folder `log` of the project is not mixed up with Go's `log`
  either: a caller that hands over the wrong one of the two is told. Where a module is not on the machine, another path proves no other type, since
  the one can be an alias of the other: a change from `github.com/go-kit/kit/log` to `github.com/go-kit/log` breaks no promise of a release.
- **`code-intel build` of several repositories no longer ends with an `AttributeError` when one with Go code comes before another.** With two entries
  in `[[repos]]`, the first with an interface in Go, the build stopped in the second one, `'NoneType' object has no attribute 'metadata'`, and there
  was no graph; a folder with a README was enough for the second. It was so since 24 December 2026 (#722). The reader of Go still knew the
  interfaces of the first repository. Each repository has readers of its own now.
- **A Python package that moves into `src/` breaks nobody, and `review`, `diff-impact` and `pr` say so.** With `shop/` moved to `src/shop/`, or `shop.py` to
  `src/shop/__init__.py`, `from shop.tax import rate` finds it as before. `review` called that an error at each import, `diff-impact` "will break" for each
  name that a file passed on. What really goes on the way, and what moves under another name, is told as before.
- **`diff-impact` and the pull request comment count a call that stands at the top of a file.** When a parameter of `price` or of the constructor
  of `Cart` changes, `price(1)`, `cart = Cart(1)` and a test in `it("...", () => { ... })` are told with their file and line under "may not fit".
  Before, such a file was left out as one that only imports the function, unless its call surely breaks, so the answer could be "0 affected".
  A file that only imports it, or only hands it on (`export default price`), is still no user, and `export const three = price(3)` is one user,
  not two. A function whose decorator or default value no longer fits, `@retry(3)`, is told by its name under "will break", with the reason.
- **NestJS: a prefix that is set after the app may be started already is not certain.** With `if (process.env.JOBS) { await app.listen(1); return }`
  above `app.setGlobalPrefix("api")` a route stood at `/api/guests/me` alone, though in that case Nest serves it at `/guests/me`. An `exclude` that
  is cut out of a text with `ROUTE.substring(7, 1)`, the larger number first, is read as JavaScript reads it. Existing graphs are rebuilt once.
- **A review no longer ends on a Python file that is not UTF-8.** Where a change brings a field that no class had so far, its name is looked up in the
  other files, and the first one in another encoding, Latin-1 for example, ended `code-intel review` with `UnicodeDecodeError`. An incremental build
  said "Incremental build failed" there and built the whole graph anew. Such a file is read like everywhere else now: what is no UTF-8 is replaced.
  New since 24 December, with the links to fields.
- **An annotation that a Python function gets is no change for who calls it.** `def price(n)` that becomes `def price(n: int) -> int` runs every
  old call as before, and `diff-impact` and `pr` listed each caller under "may not fit": a file that got its types in one go named all who use
  it. The same type in other words is none either: `Optional[int]` and `int | None`, `List[str]` and `list[str]`, `dict` that becomes
  `Dict[str, Any]`. What is still told: a type that is another one now, a result that can be `None` now, and every annotation of a function under
  a decorator that is not Python's own, since `@app.get("/")` reads it to know what it gives.
- **`review` no longer ends in a traceback when a changed file loads a module inside a function.** With `global rate` and then `from app import rate`
  in a function, and a function `rate` that the same change takes out of `app/rate.py`, it stopped with `StopIteration` and said nothing at all.
- **The first answer after an edit can come sooner in a TypeScript project that hands paths to packages.** A package can load code by a path: a folder of
  migrations, the file of a job. To find such code, each text that a project hands to a package or writes in its settings was held against every source
  file, though most mean none. In ghostfolio, a service of 1,847 files, that took a sixth of the answer. Such a text is looked up in the ordered list of the
  files now.
- **Rust: a glob brings in what can be seen from where it stands.** With `mod m { pub use crate::a::*; pub use crate::b::*; }` a call `m::go()` led to a
  `fn go` of `a` that is private there, though Rust runs the `pub fn go` of `b`. The same for what `a` itself brings in by a private `use`.
  - A project with a module that brings in hundreds of others is built faster once more. Behind 200 lines like `pub use message::*;` a name was looked
    for in one file after the other until one had it. Now only those are asked that have it. A build of teloxide takes about 5 seconds of processor in
    place of about 9, and one of a thousand files that all give their names to one module 4 in place of 17.
- **NestJS: a controller belongs to the apps that import it, not to the nearest `package.json`.** With the app in `apps/api`, its
  `setGlobalPrefix("api")` and the controllers in `libs/guests`, a route stood at `/guests/me`, as certain, and no page's request to `/api/guests/me`
  reached it; of two apps in one package neither had its prefix. Each app that imports a controller has its route now, at the address that it
  serves, and `exclude` is read as Nest reads it, as a pattern. Existing graphs are rebuilt once.
- **`diff-impact` answers when a Rust call has a sign in front of an argument.** After a change of the parameters of `price`, a call `price(-1)`, `price(!a)`
  or `price(*b)` ended the whole answer with an error. It is judged like any other call now.
- **A page that sets an address only sometimes is no longer certain to ask for that one alone.** With `let base; if (beta) base = "/v2"; send("/orders", { base })`,
  where `send` has `base = "/api"` as its default, the link went to `/v2/orders` as certain, and nobody was found to ask for `/api/orders`. Every route
  that ends so is named as possible again. The same for a variable of another file, for one that is `null`, `undefined` or empty, and for a key that an
  object does not begin with. What has a value on every way is read as before. Existing graphs are rebuilt once.
- **`impact` finds who sends an event also for the second function that is given for it.** After `bus.on('order:done', { before, after: () => load() })`
  it said "none found" for `after`, though a page sends 'order:done'.
- **`callers` and `impact` name a call through a field again.** After `self.price = price` the line `self.price(2)` runs the function `price`, and it
  stood under "Not it", for the field has the same name. It is listed for you to read now, once code hands the function on by its own name: as a
  value, `Till(price)` or `Till { price }` in Rust, as what it gives for that, `price.s(3)`, or to a decorator of the project. To call it, to compare
  it with `==` or `is`, or a line that is only `price.cache_clear()`, hands nothing on. In TypeScript a member that an interface, a type or a class
  declares with the type of a function, without code of its own, counts as such a field: after `return { price }` for a `Box`, or
  `return { ...fees }` with the whole module, `b.price(2)` is listed. In Python and Go a method counts as handed on also where the type of `x` in
  `keep(x.price)` is not known.
- **A TypeScript class that loses its constructor names who gives it something.** `constructor(readonly n: number)` goes, another file still says
  `new Cart(1)`, and tsc stops there; `diff-impact` named nobody. It says "will break: `Cart`: it has no constructor any more" for `new Cart(1)`, for
  `super(1)` in a class below, and for who builds a class below that has none of its own. Where the constructor of a base answers now, the call
  has to fit that one. Who only names the type, calls a method or builds one with nothing is not in the list.
  - A class is not listed any more when only the constructor of a class below it changed.
- **The page that `explore` opens says at which lines a field is only possibly read or set.** Of a function that surely reads `price.amount` in line 4 and
  perhaps in line 5, where `either` is a `Price` or a `Cost`, it said "reads it in lines 4, 5". It says "4, 5 (uncertain)" now, as `callers` does.
- **A line where a field is only possibly read or set says so, in every answer.** `const a = price.amount` and `either.amount`, with `either: Price | Cost`,
  in one function are one link, which is as sure as its surest line. For TypeScript, `callers`, `impact` and `diff-impact` showed both lines as sure, and for
  Python `diff-impact` did. The second line is marked as uncertain now. Existing graphs are rebuilt once.
- **`code-intel dead` no longer calls a function unused whose only use stands in a file that Python cannot read.** A build takes the names that stand in
  such a file for uses. An update did not: a use that came or went there after the last whole build was missed, as in a new file that is half written or in
  code for an older Python (`asyncio.async(...)`). A file that could be read before and has a syntax error now still answers as it was.
- **Python: a parameter or a result written as a type variable has the type that it is bound to.** With `T = TypeVar("T", bound=Cart)`, `cart.total()` of `def pay(cart: T)` and `load().total()` of
  `def load(kind: str) -> T` had no link, so `callers` and `impact` of `Cart.total` left them out. Where an argument or the class says
  what `T` is (`def find(kind: type[T]) -> T`, `class Bag(dict[str, T])`), nothing is claimed of the bound.
- **The title of a test is no line that may use the function.** In TypeScript and JavaScript `impact` and `callers` listed `describe("price", ...)`
  among the lines that may use `price`, so the answer was not whole. The first text of `describe`, `it`, `test` and what else a test runner names its
  tests by is now counted with the words in comments, `test.describe`, `it.skip`, `it.each(...)` and a `test` made with Playwright's `extend` as well. A
  function of the project that is only called `it` is none of these, and any other text, `vi.spyOn(shop, "price")`, is listed as before.
- **`callers` tells where a class builds one of its own.** A method of `Node` that says `Node(..)` stood among the callers from outside. Now these
  places have a heading of their own, with their lines: `In the class itself: 2 lines, 1753, 1787`. A class that only it builds says so, and not
  "no callers".
  - The command, its `--json` (`own_uses`) and the server's tool say the same. They are in no number. So the number of callers of such a class is
    smaller than before, also by the functions that stand inside its methods. `impact` has the places in its line "Inside itself", as before.
  - Told by both, too, where there was no link before: `type(self)(..)` and `self.__class__(..)` in Python, `new this(..)` and `new x.constructor(..)` in
    TypeScript. In Go only the lines that build one are told, not those that name the type; in Rust `Self { .. }`, `Self::new(..)` and every function of the
    type without `self` that gives one by value, or in a tuple, an array, `Option`, `Result`, `Box` or `Vec`.
- **Go: an update sees that a package arrived on which a library leans.** Where a library embeds a type of a package that was not on this machine, `callers` had the
  lines of that type to read until the next full build, also after the package had come into `vendor` or the download folder.
- **A test command that you copy runs what it says, and nothing else.** The other way to run a test, or that a command is the whole test script, stood
  behind a `#` on the same line. A plain zsh, which a Mac starts with, takes that for more arguments: `node --test a.test.mjs   # by itself: without the
  rest of the test script` ran a second test file. The command is alone on its line now, in the terminal, in the MCP answer and in the comment on a pull
  request, and the note stands below; `--json` has it in `notes`, and `tests-for --command` prints it to stderr. A name with a line break or another
  control character is written `$'a\012b'`, so nothing in a name can start a command of its own.
- **A Svelte or Vue page is no longer called unreadable while it is fine.** After an edit of the markup, such as one more button, a question said "cannot be read now,
  line 9 has a syntax error" and answered with the page as it was before. It reads the page as the build does now. A page that is half written is still told.
- **A Playwright test gets a command that runs it, also when it takes `test` from a file of your own.** In the comment on a pull request and in
  `tests-for`, `tests/api/links.spec.ts` with `import { test } from './fixtures'` got `pnpm test`, which is vitest and never runs it. It gets
  `npx playwright test` now, started in the folder of the Playwright settings that take the file by their `testDir`, and with
  `-c playwright.api.config.ts` where these are not the ones that Playwright finds by itself.
- For contributors: the tests of `changes`, `tests-for` and `diff-impact` share a repository where their cases differ in one
  file.
- **A change that takes an import out is looked at in seconds, not minutes.** When a file no longer imports `json`, others may have taken it from there, and
  `diff-impact` and `review` look for them. They went on through every file that has a `json`, also through those with an `import json` of their own: one
  line that went led to 1,150 modules. They go on only through files that import the name from the one that lost it.
- **A page keeps its request whatever other files the project has.** With `next = (path) => fetch("/api/v1" + path)`, `next("/orders")` in a page was a
  request or none, by whether another file with such a function came before it in the alphabet. It is a request in every case now, also where no route
  of the project answers it. Existing graphs are rebuilt once.
- **A review rests only on graphs that this machine's own builds and reviews made.** They note each one in the repository's git folder, and a build that updates a
  graph asks the same. The first build after the upgrade that has something to do reads the whole project,
  and so does a first review that comes before it; stored embeddings stay, and a damaged file of them is made anew.
  A project that commits `.code-intel/` gets the quick start from its own graphs again.
  With the GitHub Action at `@main` each run is a whole build until the next push to the default branch, and pays for embeddings again if the workflow sets a key for
  a paid service. **If your workflow names the Action by a commit**
  (`code-intel-pr@<sha>`) and installs the newest program, as it does by default, change it to a newer commit or to `@main`, and if a CI job of your own carries `.code-intel/` between runs, let it carry
  `.git/code-intel/`, too: else each run is a whole build.
- For contributors: the test of an agent that runs out of time no longer waits for the limit, and the tests of the docs pull
  request and of a review with cut findings no longer prepare the same repository twice.
- **`Cart().log()` breaks for sure when `log` is gone from `Cart`, also where a class below still has one.** `diff-impact` and the comment on a
  pull request called the line unclear, so the check passed. An object that is made by the name of its class, on the spot or in a variable of
  the function, is of that class and of none below it: **will break**. A parameter `cart: Cart` stays unclear, since it may be of a class below.
- **An import from `./Card` is no use of a function `Card` that the file lost.** A review said of `import { size } from './Card'` that it still uses
  the component `Card`, only because the file has its name. What stands in the quotes of an import is not read as code any more, unless the file is gone.
- **A caller is no longer said to break for what it hands to a value that the changed function made.** With `const { log } = { log: createLogger("a") }`, a function that calls
  `log("x")` and passes `createLogger` on was told as "will break" once `createLogger` took one argument more. Now only the places that name the function are asked
  what they give it: this one "may not fit". `code-intel pr`, `diff-impact` and `prepush` say so.
- **The MCP server always ends when its window sends it a signal.** A SIGINT, SIGTERM or SIGHUP that came at the very moment in which the process of the connection went back to waiting was noted and never
  handled: both processes stayed until the pipe was closed or another signal came.
- **A search for many names is quick on a Mac with Apple's git, too.** `diff-impact` and `review` ask git where the names of a change stand. Apple's git does
  not compile that pattern: it tried each name at each word of the project. With 1,150 names one search took 100 seconds, and one that takes 120 ends the
  command with an error. What the names begin with is written once now, so git is done with most of them at the first letter.
- **An address that is written later is found through the project's own function, too.** With `get(API.orders)`, where `get` sends the request, and
  `API.orders = "/api/v2/orders"` in some file, nobody was found to ask for `/api/v2/orders`, and `let url = "/a"; if (beta) url = "/b"` before
  `get(url)` gave no request at all. Each value counts now, as it does for `fetch(API.orders)`. Existing graphs are rebuilt once.
- **A lost default export is told wherever it is imported.** Left out were files that take it through an index file which passes it on, under whatever
  name, files that import an index file as `'.'` or `'./index'`, and `import('./Card').then((m) => m.default)`,
  `const { default: Card } = await import('./Card')` and `require('./Card').default`. The files that import it are asked of the graph now. Where the
  default is a list or an object now, those who call or draw it are told, and those who only import it are not. `lazy(() => import('./Card'))` gets a
  warning: the file does not say that somebody reads the default.
- **Rust: more calls lead to the method that runs.** `Boxed::go(&b)` and `<Boxed as Build>::make()` no longer lead to an impl that is for
  `&Boxed`, wherever it stands. `Box::new(boxed).mark()` leads to an `impl Mark for Box<Boxed>`, where there is one, and not to the method of what is
  in the box. `(*&mut out).go()` is the value's own method, not that of its `Deref` target. `(&v).go()` leads to the trait's own `go` where
  `impl One for &Boxed {}` leaves it out and only `impl One for &mut Boxed` writes one. `Cache(1u16)` and `Slot { of: n }` say their type arguments,
  so an impl for `Cache<u8>` alone is not meant; where nobody here can say them, each method that it can be is a possible call.
- **Python: a build no longer slows down with the square of the ways in which a name is set.** `y = make1()` in one branch, `y = make2()` in the next, and so on, then `y.go()`: all of these were followed again
  for each class that one of them gives, so twice as many ways took four times the work; now they take twice. SymPy builds in 96 seconds of the processor instead of 371, with the same links.
- **Go: `callers` no longer asks you to read the lines where a library has the same name.** For a method `Context.Header` it listed every
  `req.Header` and `w.Header()` as a line that no link explains. Now it says whose name it is: "Not it: 123 net/http.Request.Header".
- **NestJS: a route has its version and the path of its module.** With `app.enableVersioning()` or `RouterModule.register([...])` a route stood at
  `/orders/latest`, as certain, that Nest serves at `/api/v1/admin/orders/latest`, so no page's request reached it. Both parts are read where Nest
  puts them; what cannot be read leaves the end that is known, marked `prefix_dynamic`. An optional part, `{/:lang}`,
  serves two routes, with it and without. Existing graphs are rebuilt once.
- **Fastify: each plugin has its own prefix, whatever its parameter is called.** Two plugins of one file, both with a parameter `app`, had each
  other's routes, as certain; one whose parameter has the name of the app lost its prefix; one that is written in the call,
  `app.register(async (api) => { ... }, { prefix: "/v1" })`, had none. Existing graphs are rebuilt once.
- **A request asks each address that it can have.** With `API.orders = "/api/v2/orders"` in one file and `fetch(API.orders)` in another nobody was
  found to ask for `/api/v2/orders`, and the address that `API` is declared with was told for certain; `let url = "/a"; if (beta) url = "/b"` before
  `fetch(url)` gave no address at all. Each value that is written is an address now, whichever file writes it, and of several none is certain.
  Existing graphs are rebuilt once.
- **Express, Fastify, Hono, Nest: a route whose path is put together of constants is found.** `` app.use(`${API}/orders`, orders) `` stood in the
  graph at `/latest`, as certain, and `app.get(API + "/orders", list)` not at all. Templates, `+`, constants of the file or of another, members of
  a constant object and lists of paths are read now, by the same reader as the address of a request. What only the run knows, as
  `process.env.BASE`, and a key that some file writes into, `SHOP.api = process.env.API`, leave the route with the end that is known, marked
  `prefix_dynamic`. Constants, routers and handlers are found behind a file that hands them on, `export * from "./orders"`, too. Existing graphs
  are rebuilt once.
- **Rust: what a block in a function declares counts there, and there alone.** A `use` in a closure that is handed on,
  `thread::spawn(|| { use crate::far::go; go() })`, was not read, so the call led to another `go` or to none. Of two functions, types or macros of one
  name, in two blocks of a function or in a block and in the module, each call led to the last one, and `dead` named the other, which is in use.
- **`build --scip` says which indexers run the project's own code.** The help and the precise mode page named
  rust-analyzer and scip-java without a word that the first starts build scripts and macros, and the second the
  project's Maven or Gradle build. `code-intel` itself never starts an indexer.
- **The tests to run come with a command that can run them, in Go, Rust, JavaScript and TypeScript, too.** The comment on a pull request,
  `diff-impact` and `prepush` said `python -m pytest pay/pay_test.go`, whatever the language. They say `go test ./pay -run '^(TestPrice)$'` now,
  `cargo test --test pay -- prices`, or the project's own test script with the file, as `tests-for` does. Python is as before.
  - Tests in a language that has no runner here are named as files, without a command.
  - `--json` has the commands under `test_commands`, beside `tests`.
  - In all of these and in `tests-for`: a Go module in a folder is entered first (`(cd server && go test ./pay)`), and a Rust file that several
    tests share (`tests/common/mod.rs`) is no test target of its own.
  - A test in the folder of a route (`app/[slug]/page.test.js`) is run, too. jest, playwright and `node --test` read a name as a pattern, so
    `node --test` found nothing there and was green; where a script starts it, the command is the whole script now.
  - A test that imports `@playwright/test` gets `npx playwright test`, where the project's test script starts jest, vitest or another test
    program: it never ran there.
  - A Go test that is a method of a suite (testify) is run with its package: `-run` finds functions only, and was green without it.
  - A test file that the diff edits runs whole, and is listed in Go, JavaScript and TypeScript wherever it lies (`pay/pay_test.go`). What a test
    only reads (`tests/data/orders.json`) is not in `tests` any more.
  - In a terminal a command is one line, however narrow the window is.
- **`callers`, `impact` and `sites` know the lines where a type names itself.** In Go each header of a method names its type, `func (s *Shelf) Put()`, and the answer
  said of these lines that no link says what is meant there. They stand under "Inside itself" now, as a field of the type that it is in does, `next *Node`, in
  every language: nobody has to read them to find a user, and a rename has to edit them.
- **`impact` gives the same answer in every session.** Where TypeScript classes under a decorator of your project use the symbol, their names under
  "hand one of these on as a value" stood in another order each time the server or the command was started, and in a long answer other names had
  their lines shown. The order stays the same now for as long as the project does.
- **A Vue or Svelte component that changes to `<script setup>` is no lost default.** `review` and `diff-impact` said of its file that it "has no default
  export any more", an error with every file that imports it, though nothing breaks: a component is the default of its file, whatever its script says. The
  same for a file that says `export * as default from "./all"` now. And a deleted component without an
  `export default` that others still import is told now, too.
- The steps in `docs/precise-mode.md` that use an empty repository work as written: that repository needs one commit.
- **A new function that only has the name of a deleted one is not told as still using its methods.** A file with `createWSContext(ws)` was deleted and
  another package got a function of that name; its `socket.close()`, on a socket of the browser, was told as a call of the removed `close`.
- **Python: `if lambda: ...:` at the top level of a file no longer ends the whole build.** A lambda without parentheses as the condition of an `if`, `elif` or `while`, or as what a `for`, a `match` or an
  `except` takes, was read as a statement of the module and asked for its name, and the project got no graph at all.
- **A function that you rename to `_key`, with a new `key` in front of it, is not told as broken.** A review said that the helper inside it was
  removed and still called: it looked for the call in the new function that has the old name. Each line is asked by the function it stands in now.
- **Rust: a call inside a macro at the top of a file no longer ends the whole build.** `once!(SUM, Price(1).total())`, where two traits
  have a method `total`, stands in no function. Since the change that finds the method which Rust runs, its search asked for that
  function's own trait, and the project got no graph at all. The call has its link now, as one in a function has.
- **A review by the `claude` program says when its answer was cut.** An answer that reached the model's limit just behind an issue was read as a whole
  one, with the issues that came by then and no word of the rest. It ends with "the review reached its output token limit" now, as with an API key.
- **The first TypeScript of a project is in the graph before you commit it.** In a project without any, a new `price.ts`, `price.js`, `Price.vue` or program of
  Node.js was left out of every answer, and `build --incremental` said that nothing had changed, until the file was committed or something else was edited.
- **`impact` in Go no longer names the address of a package, or a comment of an assembler file, as a line that may use your function.** For a method `sort`
  the text `"example.com/kit/sort"` counted, and so did each comment in a `.s` file that has the word, so an answer that had every user was not whole.
- **A model's answer that lacks only its last bracket is read.** A review ended with "the model's answer cannot be read" and lost all that it said. The same
  reader takes the answers about a fix, about what the author accepts and of the model that checks: a backslash that JSON does not know cost the first
  two their whole answer.
- **A review no longer names a line that uses another definition of the same name.** A class lost its method `createMiddleware`, and each call of the
  function `createMiddleware` beside it was told as a use that will fail. A line that the graph of the old side already leads to another definition
  is no lost use.
- **Rust: a type, a function or a method that one file has twice, for two systems, is answered with both.** With `#[cfg(unix)] fn pick()` beside
  `#[cfg(windows)] fn pick()`, `impact crate::pick` named the users of the first alone and said that this was all. `callers`, `impact` and
  `context` now show each version with its own file, line and users, and `pick#2` means the second alone.
- **Rust: of several methods with one name, a call leads to the one that Rust runs.** It went to the first in the file: `Boxed::make()` to a trait's `make` beside
  the type's own, `b.mark()` to `mark(&mut self)` where a trait's `mark(&self)` runs, a `Cache<u16>` to the method of `impl Cache<u8>`, `bag.put(at, key)` to
  the first `impl Put<..>` whatever `key` is, and a call to a trait that is not in scope, as `waker.wake()` to a project's trait for `Waker`. Where the code does
  not say which one it is, each is a possible call.
- A FastAPI or Flask route on a router class of your own (`class AdminRouter(APIRouter)`) has its whole address now, with the prefix that the
  class hands on; so has one on an app that a function is given. Where the beginning cannot be known, the route says so. Before, such a route
  stood in the graph at an address that no client asks for, and the pages that call it had no link to it.
- **A default export that a change takes away is told, with every file that imports it.** `export default function Card` became `export function Card`: each
  `import Card from './Card'` failed, and `review` and `diff-impact` said nothing, for the function was still there. Whatever name a file gives to the default
  that it imports, its lines are named now, and `export { default as Card } from './Card'` too.
- **A React component that you wrap is not told as gone.** After `const Card = observer(...)` with the same `export default Card`, a review
  said that each file with `import Card from "./card"` will fail. A default import is followed to what is the default of that file now, also where
  that has another name, none, or comes from another file. Where nothing is the default any more, each use is told as before.
- **A method that a class still gives by a field is not told as gone.** After `createMiddleware = this.defineMiddleware`, the old name kept for its callers,
  a review said that each call of `factory.createMiddleware()` will fail. The same in Python for `create = define`. The other
  method has to be declared as the old one was, and the field may not be more private.
- **A review no longer ends at a file whose name is no UTF-8.** An old test file can have such a name. On a Mac, whose disk cannot hold it,
  the review stopped with "Illegal byte sequence"; where the change itself touched the file, it stopped on every system. On a Mac that file
  alone is left out now, as by git's own checkout, and is named; what the change says of it is reviewed.
- **A question no longer undoes the options of a build that ran beside it.** A command or an agent that asked while `code-intel build
  --exclude vendored/` ran could build over that graph right after it, with the options of the one before: the excluded files were back
  until the next build. A question looks at the graph again now when another build has published one.
- **Of several base classes the one that answers is asked.** `class Cart(First, Log)` loses its own `log()`: `diff-impact` read the call
  against `Log.log` where `First` stands for another class (`from shop import A as First`, or `First = A`), and said "will break" of a call
  that fits. And a base that comes before the others, or two that change places, let another method answer, and nobody was told: such a call
  is read against that method now. The graph knows the order: the link from a Python class with several bases to each of them says which
  one it is.
- **Rust: a build no longer ends at a `cfg` with about 500 options or more.** Whether two `cfg`s hold together was worked out one option inside the
  other, as deep as there are options, and Python stops that at a limit.
- **A server for other machines goes on leaving out what its graph leaves out.** With a change that you hide from git, a server that was
  started on a graph built with `--exclude` told the excluded files, too, once that graph had been updated three times beside it. Where
  a graph that was built with options is deleted meanwhile, with such a change or without one, the server says so and gives no answer until
  it is built again: it answered from a new graph, built without your options.
- **`code-intel sites` no longer takes another object's attribute for the field.** In `Row(x.a)` a value gets into the field `a` by its
  position, and the `x.a` there was listed as a sure use of it: who renamed the field by that list edited a wrong line. So in TypeScript,
  for `new Row(x.a)` where the constructor makes the field, and in Go, for `Row{x.Host}` where the type of `x` is a library's. That the
  function sets the field is told once, by that line as one to decide or by the link. Existing graphs are rebuilt once.
- **What only a dead circle uses is dead too.** Two functions that call each other, and that nobody else calls, were found. What only they
  call stayed "alive: has live callers".
- **A review reads every file of the commit.** Folders that a project keeps out of its releases (`export-ignore` in `.gitattributes`: often
  `tests/`, `scripts/`, `docs/`) were missing on both sides of a review: a caller there was not named, and what only they use could be
  called dead. A review names them now, and the folder that `--backend claude-agent` reads has them, too.
- **Python: every build ends again.** Where names are set from their own calls (`up = node.parent`, then `node = up()`), a build could stop with
  "maximum recursion depth exceeded", and a build of files with many such names could go on without an end. A function that a function gives
  back is not followed for now, so calls through one have no link until that comes back.
- **An edit of a value that Python code names inside a sum at the top of a file is seen by the files that import it.** After `n = 1 + len([cart := Cart()])`
  became `cart := Order()`, who imports `cart` kept the links to `Cart` until it was edited itself.
  - Your next build builds the graph once in full.
- **Rust: a review tells a field, a method and a function of one name apart.** A function `iter` was removed, and `aliases.iter()` was told as a call of it
  that will fail. Behind a dot stands a method if it is called and a field if it is not, and never a function.
- **Python: a build ends where a name is set from its own call.** `task = task().then`, also in a loop, by two names in turns or in a field, ended the build with
  `RecursionError: maximum recursion depth exceeded`, and the repository got no graph. Such a name is followed as far as any other chain now, and then left.
- **Hono: an app that is mounted in a chain has its path.** `app.route("/orders", orders).route("/bills", bills)` gave the routes of `bills` at `/`,
  as certain, and `app.basePath("/api")` and `app.use(guard).get(...)` gave none. What gives the app back stands for it now, in Express, too. An app
  that is mounted on something that cannot be read, `createApp().route("/bills", bills)`, is no longer shown at `/`: its routes are `/bills`, marked
  as open in front. Existing graphs are rebuilt once.
- **Go: what each exported function, field and variable of the standard library gives is known.** Of `httptest.NewRecorder()` or the fields
  of an `http.Response` the build knew only that they exist, so a call further on, as in `w.Result().Body.Close()`, had no link.
- **Rust: two `cfg`s that no build has together are told apart however many options they name.** With more than ten options in the two, as in
  tokio's `cfg_process_driver!` and `cfg_not_process_driver!`, code under the one could have a link to code under the other.
- **In a project with Rust, C or another language whose update takes long, an answer follows your settings files.** A question beside such a
  language left an edit of `pyproject.toml` or a workflow to the next build, and yet looked for unused code by the edited
  file. A function that you had named there stayed "alive" after you took the name back, and `build --incremental` did not see it. Now the
  question takes such an edit in, as it does in a project of Python and TypeScript alone. Where an edit needs a build of the whole graph
  (it moves imports, or it is a `Cargo.toml`), the answer has all of that file as it was before, and says so. This also closes the way,
  named as open before, by which a change of such a file that you hide from git could reach `code-intel serve` for other machines.
- **Dead code: a `conftest.py` counts as a test's file wherever it lies**, in the root of the repository or in `testing/`, too. Code that only such a file uses is told as
  "possibly dead: only reachable through test files"; it was taken for used. And a helper in it that a test calls is not suspected any more (`dead --possibly --tests`); what
  nobody uses there is dead, as before.
- **Text in a change can no longer leave its line in the question of `code-intel review`.** A carriage return inside of a changed line was read as the end
  of the line, so what came after it stood at the left edge of the diff, where a model takes it for something else than changed text; and three backticks in a
  Markdown file ended the block that the diff stands in. A lone carriage return is shown as `␍` now, and the block has a longer fence where the change has one.
  Lines are counted as git counts them, also in a file with a form feed or another rare line separator: the review named the wrong line there.
- **`AppError.code` means the field in your program again, not also the one of a class that a test declares.** In TypeScript, JavaScript and Go
  `callers` and `impact` asked which of the two you meant, and `context` gave no answer.
- **Rust: a function that only a macro call outside of any function uses is no longer told "confirmed dead".** A helper of
  `fuzz_target!(|data: &[u8]| { parse(data); });`, `criterion_group!(benches, sort)` or `proptest! { .. }` stood under dead code, though it runs.
  Such a call is read as one in a function is, and `callers` names the calls in it. What only the macro calls of a test module use is told as
  reachable through tests only. A local in a macro's arguments is no longer taken for the function of its name:
  `run!(let parse = |n| n; parse(1))` had a certain call to `fn parse`. And a call of a trait's function that an impl has for each type has its link:
  `Bytes::from_request(req, state)` with `impl<S> FromRequest<S> for Bytes` had none where the type of the first argument is known.
- `code-intel pr --post`, and so the GitHub Action, edited the first comment on a pull request that holds its hidden
  marker, whoever wrote it. Somebody who had pasted the marker into a comment got the report written into that comment. It
  now edits only a comment that its own account wrote, and writes a new one when there is none.
- `code-intel review --graph-tools` took `WishCart.total` for `Cart.total`, because the one name ends with the other. When
  only `WishCart` had such a method, the model got its code and callers as the answer.
- `code-intel review --run-tests` called a failing test that the change itself adds a proven regression that "passes at the
  base". It never ran there. It is no longer called proven (`major` in place of `blocker`), and the reason says why.
- **Python: a comment behind a decorator is no part of it.** `@property  # type: ignore` was no property: `callers` named nobody who reads it.
  The same held for `@cached_property`, `@classmethod` and every other decorator that is told by its name. Existing graphs are rebuilt once.
- A function that returns the words "do not edit", or a decorator named `@generated`, made a review treat the whole file as
  generated. The words count only in a comment or in the module's docstring now.
- **An edit that you hide from git while a server for other machines makes its answer is not told any more.** Where one change was hidden
  already, the server writes a second folder without it, and that takes a second or more: a file that you hid in that time was told once.
- For contributors: the tests that compare Python itself with the graph on random projects build those projects once.
- For contributors: the tables of Python call cases are built once for each table, with a file for each case, and no longer
  once for each case.
- For contributors: what an update does to the links of files that nobody edited is one test with fifteen small stories. Two
  older tests of it compared only full builds and never looked at the update.
- **A server for other machines sees every edit, also where a change of yours is hidden from git.** It then answers from a second folder
  without that change, and wrote this folder again only when the graph changed: a use that you wrote into a page of HTML, Markdown, SQL or CSS
  was missing in `callers` and `impact`, though they said that every line is as it is now. And an edit that you hid while a question brought
  the graph up to date was told once; the server looks again now, and refuses.
- **Python: `try: from ._version import version`, `except ImportError: version = None` names both.** Who reads `version` was linked to the
  variable of this file for certain, and never to the one that the import takes. Now each statement that may have bound the name last
  counts, also a star import, and each is told as possible; one that surely comes last is certain. `callers` of a function of that name leaves
  such a line to read. Existing graphs are rebuilt once.
- **Rust: a field that only the Windows version of a type has shows who reads and who sets it.** With `#[cfg(unix)] struct Handle { fd }` beside
  `#[cfg(windows)] struct Handle { raw }` nobody was named for `Handle.raw`, and `handle.raw.close()` had no link to `close`: a value was asked for the
  fields of the first version alone. `callers`, `impact` and `context` find it as `Handle.raw`, and a field that both versions have in each of them.
- **`code-intel review` tells a caller that you renamed or moved and that still uses what you removed.** You removed `rate`, and in the same change
  renamed the file or the function that calls it: the program is broken, and the review said nothing or only gave a warning. And a line is no
  longer called broken for a comment, a text, a variable of its own or another object's member with that name, nor where a package or another
  file gives the name now (`from taxes import rate`), whether you edited the line or not.
- **A request leads to the application's route, not to a stand-in of a test.** `fetch("/members/7")` of a page was linked as certain to the fake server
  of a test that serves `/members/7`, and `callers` of the real handler of `/members/:id` did not name the page. The application is asked first now,
  however exact the other path is: before a server that tests alone load, and before one that stands in a test. A test asks what it loads itself
  first, then the application, and never the server of another test. Where only a test shows a route, the link is a possible one.
  Existing graphs are rebuilt once.
- For contributors: the tests of an upgrade under an open window take half the time, and two of them see the fault that they are
  there for again.
- **The docs say what a review shows.** `docs/review.md` promised the changed symbols by callers and the tests that reach the change below the
  findings of `code-intel review`. No command printed them. It says now that the issues stand there, worst first.
- **An update knows the first override of a TypeScript method when it comes, or goes, in another file.** The method that is overridden is marked for it,
  and its file was not touched, so the mark kept a path that nothing has, or stayed when the override was gone, until the next whole build.
- **Python: a function that a package gives under another name has its callers.** With `from ._impl import _load as load` in a package,
  `from pkg import load` and then `load()` had no link: `callers _load` left the caller out, and `_load` could be called dead. The same for a
  class, as a type and as a base class.
- **A call in the computed name of a method has its caller.** `class Shop { [key("open")]() {} }` and the same in an object: nobody called `key`.
  A test found it that puts every kind of TypeScript and JavaScript into every other one, and holds that the build ends and each call has a caller.
  Existing graphs are rebuilt once.
- **Python: fewer wrong links under a decorator of your own.** After `@swap def make() -> Cart`, where `swap` returns a function that gives something else, the calls
  on `make()` went to `Cart` as certain. They are possible links now, unless the text of the decorator shows that it hands on what `make` gives:
  it returns the function itself, or one that returns `f(...)`.
- **Python: a call on what a task or `asyncio.gather` gives is linked.** After `user, page = await asyncio.gather(get_user(), get_page())`, calls on `user`
  and `page` had no link, nor had those on the result of `asyncio.create_task`, `ensure_future`, `shield` and `wait_for`, awaited or by `.result()`.
- **Python: a parameter that is assigned again has its new type.** After `timeout = Timeout(timeout)` or `if isinstance(url, str): url = URL(url)`,
  calls on the name went to the type that the function's signature says, or had no link. Now each place takes the assignment that reaches it. Where
  only some runs come through one, both links are possible. The same holds for `self.url = url` and for what the function returns. Of a list or a dict
  that is made anew (`items = [*items, Item()]`), what the code puts in it counts, and the written type for the rest.
- **The first file in a folder that a package loads is in use at once.** With `new Umzug({ migrations: { glob: "migrations/*.ts" } })` written first
  and `migrations/one.ts` added later, in a new folder, `code-intel build --incremental` called the migration dead until the next whole build.
  - Your next build builds the graph once in full.
- **Rust: a method that `unix.rs` and `windows.rs` each write for one type has its callers in both files.** The first file's had all the calls, those from inside the
  second file, too, and the second file's was told dead. A type that stands twice, once for each system, is
  one type to who reads and who sets its fields, and a use under a `cfg` leads only to the one that is built with it.
- **C: a macro that its header takes back again no longer hides a function.** After `#define fetch other`, `#undef fetch` and a function
  `fetch` in one header, a call of `fetch` led to the macro.
- **A review names the same first users of a function, whichever way its graph was made.** Of many users a review shows the first ones. After an edit it brings the
  graph up to date, and there some links stood elsewhere than in a graph that is built whole: in Python the calls into a file that is loaded by its path and those on a
  value without a type, in TypeScript the bases, the fields and who hands a function on. So it could name other users for the same commit. Both have one order now. No
  link was missing or wrong.
- **A file that a package loads by its path is no longer called dead after an edit in another file.** One file says `migrator("migrations/*.ts")`,
  another one has the function, `migrator(dir)`, that gives the path to a package: `new Umzug({ migrations: { glob: dir } })`. When an edit made
  that function begin to give it on, `code-intel build --incremental` did not look at who calls it, and the migrations stood there as dead until
  the next whole build. A function that gives it on through a third file is followed as well.
  - Your next build builds the graph once in full.
- **A Rust symbol is found by the path that its crate gives it out under.** `callers` with `axum::Router`, which is written in `axum::routing` and given out by a
  `pub use`, said "No symbol named", to an agent as in the terminal. The path is followed as the compiler does it: through `pub use inner::total as sum`,
  `pub use inner as api`, `pub use inner::*`, through other crates of the workspace and a crate that `Cargo.toml` renames. `State::Open` finds its enum.
- **A long TypeScript or JavaScript file builds in a time that grows with its length.** Five things were gone through anew for each thing in a file:
  its symbols for each value that a function gives back, its declarations for each function that is asked for, its symbols for each call outside
  of a function, a list for each place that fills or reads it, and the names of a long `export { ... }`. A project with a copy of TypeScript's own
  compiler took minutes.
- **`code-intel dead` no longer names a function that a settings file names by its path.** The handlers of Serverless and AWS SAM
  (`handler: src/orders.create`), the graphs in `langgraph.json`, the factory in `uvicorn shop.web:create_app`, tasks, plug-ins and classes in
  packaging or logging settings, a handler named by its compiled file (`dist/orders.create`), and the commands in a `setup.py` or in the `pyproject.toml` of a project in a subfolder were listed as confirmed
  dead, since no code calls them. In the public `serverless/examples` that was so for 113 functions. The verdict now names the file and
  the line. A path in a comment, in a sentence or in a test's data keeps nothing.
- **Rust: a call that is compiled on Unix alone is not linked to the Windows function.** With two functions `open()`, one under `#[cfg(unix)]` and one under
  `#[cfg(windows)]`, the statement `#[cfg(unix)] open();` had a certain link to both, and so had a whole function under `cfg(unix)`.
- **Python: `Box(1)` runs the `__post_init__` of a dataclass, and a `__new__`.** Only `__init__` was linked to the class that it makes, so after a
  change of one of the others `impact`, `callers` and `diff-impact` named nobody. Now each method that Python runs to make the object is
  linked, inherited ones too. The `__init__` of a base that a dataclass hides with its own is linked no more, nor are those of an `Enum`:
  `Color(1)` finds a member and makes none. Existing graphs are rebuilt once.
- **Rust: a call by a name that means one thing on Unix and another on Windows leads to both.** With `#[cfg(unix)] use unix::open;` beside
  `#[cfg(windows)] use windows::open;` one of the two had all the calls, and the other was told dead with everything it calls. The same holds for two globs, two
  `mod`s of one name, a definition beside a `use` or a glob, and the methods of a type behind such a name.
- **A TypeScript or JavaScript project with a long list builds fast again.** For each object in a list the whole list before it was read, so
  a file of seeds or translations with twice as many rows took four times as long. The place of an element is asked for only where a tuple's type
  needs it.
  An element behind a spread one, `const rows: Row[] = [...old, { run: (x) => x.go() }]`, has the type of the list now, and one behind a hole,
  `[, second]`, its own place in a tuple. Existing graphs are rebuilt once.
- **`code-intel sites --name price` prints the lines that call or decorate with a `price`.** It said "3 lines in <module>, sum_up" without file or number,
  and then "every hit is listed above". Each line stands under the symbol that it reaches now. Where a section is cut, the last line says how many
  hits are not listed and which `--limit` lists them.
- **`code-intel impact` called the answer for a decorated TypeScript class whole, though a decorator of the project gets the class.** `@register class Orders {}`
  without `export` was told as "Whole: no other line of code ...", where the same class with `export` had the line of the decorator under what is handed on.
  Now both have it, and so have a class in a function and a field that holds a function, `@bound run = () => ...`.
- **`code-intel dead` no longer names a Rust function that is handed on as a value.** `Some(done::<u8>)`, `callback as *const ()`, the last
  expression of a function, a match arm, `const F: fn() = start;`, `S { callback }`, `vec![callback]`: in these forms, most of them callbacks
  for C, the function was listed as confirmed dead. Now a function is in use wherever the language has an expression, in the tokens of a
  macro, and by a path in an attribute (`value_parser = super::port`). A local variable of the same name keeps nothing.
  - **`code-intel dead` asks each language what a test is.** In Rust that is `#[cfg(test)]`, `#[test]` and the `tests` folder beside `src`, in Go a
    file `*_test.go`. Before, a Rust file `src/test_seeder.rs` or a folder `src/spec/` or `test/` with ordinary code counted as tests: what only
    it uses was "only reachable through test files", and what nobody uses in it was missing from the list.
- **A Go file of another module that has a declaration above its imports does not end the build.** Go refuses such a file, but it can lie in
  `vendor`. The project around it is built.
- **The routes of a Fastify server with a type provider are found.** `app.withTypeProvider<Zod>().get("/orders", …)`, also where the app gets it when
  it is made, a chain behind `register` or another route, and a plug-in that is declared as `FastifyPluginAsync` had no route: `callers` and `impact`
  of a handler did not name it, and no request led there.
- **Python: a build looks up what a file imports, it no longer goes through all its imports for each name in a call.** The same for the fixtures of
  each test. The answers are the same.
- **A project with a class in a function that looks for its own kind builds again.** `function make() { class Own { constructor(it) { while (it instanceof
  Own) { it = it.inner } this.inner = it } } ... }` in a TypeScript or JavaScript file ended the build in a `RecursionError` and left no graph. TypeScript's own
  compiler is written so, so every project that keeps a copy of `typescript.js` was hit, such as Deno.
- **A project with a `new` between two calls builds again.** One line such as `Array.from(new Set(map(rows, (r) => r.id)))` in a TypeScript or JavaScript
  file ended the build in an `AttributeError` and left no graph.
- **A name that a file only passed on is missed when it goes.** `shop/api.py` had `from shop.tax import rate`, and `desk.py` calls `api.rate()`. When a
  change deletes that import, or moves it into a function, `desk.py` fails, and `code-intel diff-impact` and `code-intel review` said nothing: the
  definition is still there. Both now name the places that still take the name from there, also as a value, as a base class, as a constant, or when it is
  a library's name. The same for `export { rate } from "./tax"` in TypeScript. There the function often goes in the same change
  as the `export` line: who imports it from that file is named too.
- **A TypeScript or JavaScript call on a value whose type nobody wrote is linked.** Before, these had no link:
  - what a function gives back: after `function open() { const bill = new Bill(); return bill }`, `open().pay()`, and chains such as
    `new Cart().add(1).add(2).total()` where `add` returns `this`, which is what it is called on;
  - the items of a list: `const shops = []; shops.push(new Shop())`, then `shops.forEach((shop) => shop.save())`, and `[first, second].map((s) => s.save())`;
  - what a callback gets: `load().then((shop) => shop.save())`, `shops.forEach(({ item }) => item.sell())`;
  - a function in a table, or one that is assigned, whose parameters have their types from the place it stands in: `Record<string, (r: Run) => void>`.
  Where several values can be there, each is a possible call, as after `load().catch(() => new Other())` or where `open = () => new Other()` is set again. So is a call on what a JavaScript list holds, where that list has a second name, is
  exported or is handed on and others may put more into it, and `save` for a parameter `run: typeof save`, which takes any function like it.
  Existing graphs are rebuilt once.
- **A TypeScript call on a value whose type has another name, or is put together from others, is linked.** Before, most of these had no link:
  - a name for a type, `type Db = Repo<Schema>`, `typeof store`, `ReturnType<typeof make>`, `Awaited`, `Partial`, `Readonly`, and `x: T` with `<T extends Entity>`;
  - `A & B`, also where only one part is known, or a condition decides the other: then the link says "possible" where nothing more can be said;
  - `A | B`: the call goes to the one that has the member, and is a possible call of each where several do;
  - what stands for `T` in a call: in `each(shops, (x) => x.save())` with `each<T extends Entity>(all: T[], run: (x: T) => void)`, `x` is a `Shop`;
  - a method whose name is written in quotes, `schema["~run"]()`, and, of several overloads, the first that takes the arguments, as TypeScript chooses it.
  A possible call of a TypeScript method has the confidence 0.6, as in Python, so what one call may run is no longer suspected of being dead.
  Existing graphs are rebuilt once.
- **A review knows who renders a component and who uses a hook.** `code-intel review` counted calls alone, so a React component or a hook that
  a change touches had no users in the blast radius, however many pages use it.
- **Rust: a field is found by its path, too.** `callers Price::cost` said that there is no such symbol, and `callers Price::rate`, where `rate` is a field and a
  method, left the field out. `Price::cost`, `crate::Price::cost` and `shop::Price::cost` answer as `Price.cost` does, in the terminal and for agents.
- **Python: a call on a value that is sent into a generator is linked.** In a function that returns `Generator[Request, Response, None]`,
  `response = yield request` gives a `Response`; `response.read()` had no link.
- **Python: code that assigns to a property is linked to it.** `app.debug = True` runs the setter of `debug`, and `del box.size` the deleter. Only code
  that reads a property had a link, so `callers` and `impact` left out the code that sets it. **Fewer wrong links:** on a class (`k: type[Box]`, `k = Box`)
  no getter runs, so `k.size` is linked as a use of the property and no longer as a call of it; so is `Box.size`, which had no link.
- **A route whose function is written in place has a handler:** `app.get("/items", (req, res) => …)`, the usual way in Express, Hono and
  Fastify. `callers`, `impact` and `trace` of it show the frontend that calls it.
- A Rust name that an answer prints with a mark behind it, `cart::size#2` (one more of that name in a file) or `cart::err!` (a
  macro), can be asked for again, in the terminal and over MCP.
- **Python: a call on what a `with` statement gives is linked.** After `with client.stream("GET", url) as response:`, where `stream` is a
  `@contextmanager`, `response.read()` had no link. The name is now what entering the value gives: what `__enter__` or `__aenter__` returns, what a
  `@contextmanager` yields, or the `T` of a declared `ContextManager[T]`. **Fewer wrong links:** where `__enter__` returns an object of another class,
  the calls went to the class of the manager.
- **A TypeScript or JavaScript file that begins with a blank line no longer ends the build.** With one letter that is not ASCII behind it,
  `const é = 1`, a call in such a file stopped the build of the whole project with "list index out of range", or was shown at a wrong column.
  Without such a letter, the text of a method in an interface, and of a field that holds a function, was cut too late by as many letters, and an
  `import()` of a path that is put together did not count as one that takes every export.
  Existing graphs are rebuilt once.
- **`diff-impact` and `code-intel review` take an import of a library for a use of your own file with the same name.** Your own `StrEnum` in `app/utils/enum.py`
  goes, and `from enum import StrEnum` elsewhere was called broken; so was `from redis import Redis` in `app/cache.py`, beside an `app/redis.py`. Both ask now
  where Python looks: its own library, the folders that the settings install, and the folder of the program that is started.
- **A Rust symbol is found by its path, by the server's tools as by the terminal.** `callers` with `Price::rate`, as rustc and the docs write it, said
  "No symbol named" to an agent. `Price::rated` of `impl Rated for Price`, a method that only the trait writes, `Bag::<u8>::open`, `Price::new()` and
  `crate::cart::total` were found by neither.
- **`code-intel dead` reads the commands in your configurations, too:** `npx vitest --reporter ./scripts/test-reporter.ts` in a workflow, `node -r
  ./src/tracing.ts dist/main.js` in `docker-compose.yml`, a target of Nx, `lint-staged`, a Taskfile. A file that only such a command names was
  confirmed dead. It is possibly dead now, and the reason names the file and the line. `cd packages/x &&`, `working-directory:` and `build: ./api`
  are followed.
- **A build asks once what a Python call is made on.** For each call without a target it was worked out a second time, and where a name is set from
  itself many times (`x = x.next()` in loop after loop) the second look doubled the time.
- **Rust: the functions that `#[serde(with = "module")]` names are in use.** serde's derive calls `serialize` and `deserialize` of that module, and both were
  told dead. They are alive now, with the field's place as the reason, and each only where the type derives its trait.
- **Rust: a method is told dead only where no call can mean it.** In `unsafe { node.as_ref().unlink() }` the type of `node` is often not known, so the call has
  no link, and `unlink` was told dead though it runs. It is `suspected` now, with the place of the call as the reason. Values in `LazyLock`, `LazyCell` and
  `NonNull` have their type, so calls on them have their link.
- **Rust: a type written in a function belongs to that function.** Where two functions each write a `struct Wr;` with an impl, as tests do, the second one's
  methods were told dead, and a trait that it implements was credited to the first one's `Wr`. Names of types and traits written in a function, in an impl, a
  signature or a field, are now looked up in the function, in those around it, then in the module.
- **Rust: a type that a glob inside a function brings in is the one Rust means.** In `fn total() { use model::*; let p: Pt = load(); p.show() }`
  the call of `show` had no link, and where the module has a `Pt` of its own, it led to that one's `show`, which never runs there. A `use` in a
  function now holds in the block it is written in.
- **A Go project whose type names stand for each other on two systems can be built.** With `type Shop Rate` in a file for Linux and
  `type Rate Shop` in one for Windows, `code-intel build` ended with "maximum recursion depth exceeded" and wrote no graph.
- **`code-intel dead` no longer calls what only a configuration names confirmed dead:** the `globalSetup` of Jest in `package.json` or a JSON
  file, the `require` of `.mocharc.json` or `.mocharc.yml`, the `migrations` of `ormconfig.json`, the folder in a script such as `kysely
  migrate --folder src/migrations`. It is possibly dead, and the reason names the file and the line, so you see at once which tool has it.
- **After an edit in Python every line of a call is still there.** A function that makes an `Item` itself, and may make one through a
  subclass (`self.item()`), has one link for both. After an edit elsewhere that link lost the first line, or kept the second when the
  subclass no longer held an `Item`. It is what a fresh build says now.
- **In a project with C++ and Python, the callers of a C++ override stay after an edit in Python.** Until now any edit of a Python file took
  them out of the graph, until the next full build: `code-intel callers` said that nobody calls the override.
  - Your next build builds the graph once in full, so what is missing today comes back.
- **`callers` and `impact` name the line `self.price = getattr(shop, "price")` for the function `price` again.** The line where a field begins was left out whole,
  as another definition of the name, though it can have the name a second time.
- `code-intel review` lost every issue of a model's answer that quotes a pattern such as `\d` or `\x1b` with a single
  backslash, which JSON does not allow, and stopped at one that quotes half of an emoji. Both are read now, also in the
  answer of the model that checks the issues.
- **An agent window keeps code-intel when its old server dies right after an upgrade.** The window looked for the new program only when the next question came: a
  server that died before that took the connection with it. Now the installed version is looked at once more, also in the middle of an installation, and
  a new one gets the questions that were open.
- `docs/typescript.md` no longer shows a table typed in by hand, counted with a judge that left out calls of functions taken from an
  object; it leads to `docs/benchmarks.md`, whose numbers a script writes.
- **Python: who sets a constant is told, with the line and the value.** `conf.MODE = "off"`, and `MODE = "off"` in a function that says
  `global MODE`, stood among those that read it, or nowhere. `callers`, `impact` and the explorer name them as those that set it now, as
  they do for a field. And what stands in a constant is used by that constant: after `TABLE = {"a": table}` the way from `table` goes on to
  who uses `TABLE`; it ended at the file. Existing graphs are rebuilt once.
- **Python: a call on an item of a list that your code writes out or fills is found.** After `args = [p for p in params if isinstance(p,
  Argument)]`, `for arg in args: arg.show()` had no link, so "who calls `Argument.show`" left it out. The same for `[Cart(), Cart()]`, a
  list that begins empty and gets its items by `append`, a set, the values of a dict, `a, b = Cart(), Bill()`, and a list that a field
  holds. An `isinstance` in a comprehension says what its variable is, as in an `if` statement. Existing graphs are rebuilt once.
- **Python: a name that only one function imports is no name of its module.** After `from shop.tax import rate` moved from the top of `api.py`
  into a function, `api.rate()` in another file kept its link to `rate`, given as certain, though Python fails there. A name that the
  function declares `global` keeps it. And where a file
  imports a name from a library, a function's own import of one of ours under that name no longer answers for the whole file.
  What a module's own `__getattr__` imports it may give for a name: a possible link. Existing graphs are rebuilt once.
- **`code-intel dead` no longer calls an import unused that is there to run its module.** `from . import tasks` in a Celery program, or
  `import shop.models` before the tables are made: no code reads the name, so the import was listed, and whoever deleted it lost the tasks
  or the tables. An import of a module of your project that registers, calls or changes something as it runs is off the list now, unless
  an import above it in the same file has run the module already. `from shop.models import Order`, where nobody reads `Order`, is still
  listed, and the reason names the line of what else that import runs. Comments that keep the imports of a whole file (`# ruff: noqa: F401`,
  `# flake8: noqa`, `# pylint: disable=unused-import`) are read, too. And of `import anyio.lowlevel` beside `import anyio` and `anyio.run(..)`
  the reason now says that `anyio.lowlevel` is never read, no longer that `anyio` is not.
- The judge of TypeScript calls (`eval/oracle/ts_calls_oracle.mjs`) says where a call goes whose function was taken out of an object
  first (`const { save } = useCart(); save()`), as it does for `useCart().save()`. So far it named no target, left such calls out of
  every count, and called the graph's right links wrong. A method of a class that is named `call` or `apply` is that method, no longer
  a call of the object itself.
- **A second review of a Go project with a `vendor` folder no longer writes out both commits.** Where the graphs of both commits were
  in the cache already, a review still wrote all files of the two into a folder and deleted them at the end, only to look into
  `vendor`. It now reads that from git.
- **`code-intel sites --name price` prints the lines that name it without a call again.** Where the graph knows whose name it is, as in `key=price`, such
  a line was only counted, without its file and its number.
- **Python: "who uses this?" names every place that reads a class, a constant or a function.** `except BadParameter`,
  `pytest.raises(BadParameter)`, `isinstance(x, Order)`, `ParameterSource.DEFAULT`, `if size > LIMIT`, `f"{LIMIT}"`, a table at the top of a
  file, a decorator's arguments and `case kinds.LIMIT` had no link, so a text search found users that `impact` and `callers` left out. Now
  the def around each place is linked, with its lines; also through the module (`kinds.LIMIT`) and where it is set from outside
  (`kinds.LIMIT = 9`). Every def of an `@overload`
  counts, and `type(self).size = 4` sets the field. Existing graphs are rebuilt once.
- **A TypeScript class that code names without `new` has a user.** `controllers: [Shop]`, `{ provide: Shop }`, `show(Shop)` and `x instanceof Shop` had no link
  to the class, so a review saw no use of it. Nor had an enum whose value is read, `Kind.Big`, or a function inside another one that is handed on. Existing
  graphs are rebuilt once.
- **`diff-impact` and `code-intel review` are better about a module that became a package, and `diff-impact` about code that goes on running.** When
  `shop/api.py` becomes the package `shop/api/`, a name that its `__init__.py` takes over from a part is there, and its users are not told as broken any
  more. A name that is gone from the project is told, also for `from shop.api import rate`, and so is a method that a class lost on its way to a part.
  `diff-impact` lists as unclear, no longer as broken, what Python does not run by itself or what is meant to fail: an annotation as `x: api.Rate` in a
  function or in a file with `from __future__ import annotations`, and a call under a `with` that is handed an error, as `with pytest.raises(AttributeError):`.
- **`explain` goes on where the code calls an interface or a base class.** It stopped at the method that the interface declares, or at that of
  the base class, and the classes that do the work were only named or not there at all. Now their code stands in that place, also where it
  never says a word of your question, and a field that holds a function (`match: Match = matchAll`) brings the function along. Asked how hono
  finds the handler of a request, the answer has its routers. In TypeScript, JavaScript, Python, Go and Rust, as far as the graph knows who
  implements what.
- **When a function becomes `async`, the review names the line that forgets to await it**, not a plain function in between that only
  returns the result to callers who do await it.
- **A field that is only written in another way is no changed field.** `diff-impact`, the pull request report, the MCP tool and the
  explorer compared the words of a field. So `kind = 'a'` that became `kind = "a"`, brackets around a value or a type, `{ 'a': 1 }` that
  became `{ a: 1 }`, or `0X1F` and `0x1f` were a change, with everybody who reads the field. They compare what it says now, in Python,
  TypeScript, JavaScript, Go and Rust. Text in a JSX element is still compared as it stands.
  - A comma that makes a tuple is a change: `names = ("admin")` that became `names = ("admin",)`, Rust's `(u8)` and `(u8,)`, a pattern
    `/,/` that became `/;/`, or a hole in a JavaScript array were passed over in silence.
  - A field of a TypeScript interface or class whose name stands in quotes (`"total": number`) is a field like any other.
- **`code-intel review --backend codex --graph-tools` could ask the model before the graph tools were up.** codex does not
  wait for a tool server that starts slowly, as it does on a busy machine, nor for one that does not start. The review then
  ran without the graph and did not say so. Now codex waits, and without the tools the review stops with the reason.
- **A review of a TypeScript change no longer takes a name for a use of a function that happens to be called the same.** For a changed
  function in an object, as `cancel` in `{ cancel: () => ... }`, the lines that name it outside the change are put beside it for the
  model. A field `cancel` of a type and a key `cancel` of another object stood there as well, and took the room of real calls. Now
  only what is read off an object counts: `x.cancel`, `x["cancel"]`, `{ cancel } = x`. And where a function reads the object by a key
  that it is given, `run = (key) => book[key]()`, a line that hands it the key, `run("cancel")`, is shown.
- **A review no longer reports a helper as gone that became a variable, an import or a parameter.** Where a function had a small
  function of its own inside, and `text = name_text` stands there now, every use of `text` was reported as "removed but still
  used". Such a use is silent now where the name is bound on every way to it. Where one way has nothing, or what stands there is
  known to be no function, it is told as before.
- **A review no longer says that a call fails because another function has the same name.** Where a file sets a name itself (`load, names =
  hooks()`), a call of it was held against the only function of that name in the project, and reported as an error. Findings that
  say "this line fails" now need a link that the code makes.
- A review compared the type of a field by how it is written. A field that went from a project's own `List` to `list`, from one
  of the project's classes to another of the same name (`from shop.a import Status` to `from shop.b import Status`), or from one
  of its classes to a library's or back, looked unchanged, and `import typing as tp` made the same type look new. The type is
  now looked up through the imports of its own module.
- **Python: a type in parentheses is the type.** `self.cart: (Cart | None) = None`, as Black writes a long type hint on lines of its own, gave no type, so
  calls on `self.cart` had no link; the same for a parameter, a variable and the result of a function.
- **`code-intel dead PATH` says when the graph holds nothing there.** A mistyped path was answered with "0 confirmed, 0 possibly dead", as if
  all were well. Now it is an error with the nearest paths, in the terminal and for the agents' `dead_code` tool.
- **A call behind `instanceof` is linked in TypeScript and JavaScript.** In `if (c instanceof Box) c.open()`, and behind
  `if (!(c instanceof Box)) return`, `c` has the class that the code has asked for, so `callers` and `impact` of `Box.open` name this call.
  Before, it was left out where the declared type of `c` says less. Where a type is written that code-intel does not read, the call is a possible one.
  Existing graphs are rebuilt once.
- **A class whose decorator is long no longer slows a review down.** For each use of such a class the decorator was walked again for each time
  it names something: 9 seconds for one use with a decorator of 2,000 branches, and the same for the next.
- **No test is given the folder of the one before it.** A question in a test could be answered from the graph of the test before, when the
  commits of both fell into one second. Nothing changes in how code-intel behaves.
- **The test of an upgrade in the middle of a question no longer fails on a busy machine.** Its old server ends when it is told to, not after
  a second. Nothing changes in how code-intel behaves.
- **A function that a TypeScript or JavaScript file hands out in `export default { rawQuery, parse }` has its callers.** After `import db from "./db"`, `db.rawQuery(...)` and
  `const { rawQuery } = db; rawQuery(...)` are linked to it, also through another file that passes `db` on. Before, "who calls `rawQuery`?" named none of them, where the same
  object behind `export const db = { ... }` had its callers. Existing graphs are rebuilt once.
- **A test no longer fails for what an earlier test left open.** It takes for an error only the warning that it is about. Nothing changes in
  how code-intel behaves.
- **Rust: `callers` of a type names the macros whose body builds it or takes it apart.** Add a field to a struct that a `macro_rules!`
  builds, and the compiler stops in the macro's body: that line is in the answer now. The name is looked up where the macro is used, as
  rustc does, so of two types of one name the right one is meant.
- **Rust: a name that both sides of a `|` in a pattern bind has its type.** In `Self::Default(route) | Self::Service(route) => route.call(req)`
  the call had no link, so `callers` left it out.
- **Rust: a call on what a generic type gives leads to the right type, also behind an `Arc` or a `Box`.** A `Handle<Order>` that derefs to a
  `Registry<User>` was shown to give an `Order`, where it gives a `User`. And with `users: Arc<Registry<User>>` the call in
  `users.first().unwrap().rename()` had no link, nor had one on `Arc::clone(&users)`.
- **What a project sets and nobody can read is no longer taken for the default, in Vue, Svelte, SvelteKit and Nuxt.** `ref<Shop | Cart>(new Shop())` and `writable<any>(...)`
  have the type that is written, not surely that of the first value, and in JavaScript a `ref` or a store may hold something else later. `$basket` of a store made by hand is what it
  holds, not the store. Where `srcDir`, `kit.files` or an `alias` comes from the environment or another file, `~/shop` leads nowhere instead of to the default folder;
  `resolve(__dirname, "src")` and constants of the file are read now. In a layer of Nuxt, `~` is the layer's own folder. Existing graphs are rebuilt once.
- **In a fresh clone of a SvelteKit or Nuxt project, `$lib/shop` and `~/shop` lead to the file.** Both frameworks write what these names stand for into a
  tsconfig that is not in git, so before the first start of the project such an import led nowhere, and what it calls was reported as dead. The rules of
  the two are known now: `kit.files.lib` and `kit.alias`, `srcDir` and `alias`, and the layouts of Nuxt 3 and 4. Existing graphs are rebuilt once.
- **A value that Vue or Svelte keeps for a component has its type.** After `const shop = ref(new Shop())` or `let shop = $state(new Shop())`, `shop.value.save()` in the script
  and `@click="shop.save()"` in the markup lead to `Shop.save`. The same goes for `reactive`, `computed`, `defineProps`, `$derived` and the stores of Svelte
  (`$items`). Existing graphs are rebuilt once.
- **`code-intel dead` no longer names the functions of a MkDocs hook file.** MkDocs calls `on_config`, `on_page_markdown` and the
  other events of the files that `hooks:` in `mkdocs.yml` lists; no code does, so they were listed as confirmed dead, and a site whose
  hooks are deleted builds without what they add. A function there that is no event is still listed, and so is one in a file that no
  settings name.
- **An agent window that is open goes on with the new code-intel after an upgrade**, on macOS and Linux. Until now its server kept the old program: each
  question was answered with "The graph ... cannot be loaded", or took longer, or knew nothing of what the upgrade brought, until `/mcp` or a new window.
  The process that the client starts now keeps only the connection, and starts the new server behind it. A window that is open while this version is installed
  still needs `/mcp` once.
- **What the build noted of a test file is read once to say which tests to run**, not anew for each of its tests that has a decorator.
- **`code-intel dead` no longer names the function that starts a Python extension module, nor a native method of a Java class.** Python
  finds `PyInit_fast` by its name in the built module, and Java finds `Java_shop_Cart_total` and `JNI_OnLoad` in the library, so no
  C or C++ code calls them, and they were listed as confirmed dead. Without them the import fails, or the call from Java. A `static` function
  with such a name is still listed: nothing outside its file can find it.
- **Files of other languages are not read as Python any more to find pytest fixtures.** In a project with Python and Rust, each Rust file with an
  attribute such as `#[inline]` whose name also stands in front of a `=` was given to Python's parser.
- **The graphs that `code-intel review` keeps in a project no longer pile up.** Each commit that it looked at left one in `.code-intel/review-cache`, 30 MB for
  code-intel itself and up to 280 MB in a large project, and nothing ever deleted one. The six that were used last stay now, whatever version of code-intel
  wrote them, and what a review left that was killed while it wrote goes as well.
- `code-intel review --docs-context` dropped a design note whose quoted line has fewer than 8 characters, such as `raise`,
  also when it was the whole line that the note cites.
- **`callers` and `sites` answer at once in a project that holds a bundle.** A minified library or a data table is one line of up to 2 MB. For each
  place of the name on it the line was read again: in a project with a copy of `html2canvas.min.js`, one line of 196,623 characters, a question for
  a short name took seconds, and before this release `sites` did not come back. Now a line is read once. The answers are the same as before.
- **A build with a Python file that no Python can read is as fast as before.** Such a file, a template or a linter's test data, was parsed about
  125 times instead of once; a project with many of them took seven times as long to build.
- For contributors: a test of clones made without their files or trees no longer fails now and then on a fast machine. Its second form could be
  answered from the graph of the first.
- **The docs say for which languages a constant's page shows who sets it: Go.** They said it of Python, too, where the page of a constant
  shows the files that import it.
- **`callers` and `impact` of a Go package variable name who sets it.** Asked about `Default`, both left out a function that only does
  `lib.Default = 8`; now it is there with its line, and the command `callers` shows to what each sets it. Until now only the page of the
  variable in the explorer had them.
- **A method that is taken from an object before it is called has its caller.** After `generate = Python().generate`, the call
  `generate(tree)` had no link, and at the top of a module `go = models.Far.go` hid `Far.go` from who calls `go()`. And with the type
  checker on, a method or a property of one of two classes leads to both: after `x = Net()`, `if c: x = Tax()` and `run = x.run`, the call
  `run(1)` was linked to `Net.run` alone, and as certain. A call that leads to one function in two ways counts once.
- **A changed field is no longer a change of the whole class.** When only a field of a class, struct, interface or enum
  changed, `diff-impact`, the pull request report, the MCP tool and the explorer said that every caller of every method of
  it will break. They now name the field and what became of it, who sets it and who reads it by the links of the graph (Python
  and Go), and the other places in the code that name it, given as unproven. None of these is in a tier.
  - Who uses the class itself is likely affected. Who builds a Python class whose constructor is made from its fields (a
    dataclass, a `NamedTuple`) will break when the new constructor refuses the old call. The same goes for the classes
    below it, whose constructor Python makes from those fields too, and for one that Python no longer lets be defined.
    Python itself decides, on an empty copy of the classes; no code of the repository runs.
  - A change of the header, of a base or of any other code in the class counts as before, and so does a changed method.
  - Python, TypeScript, JavaScript, Go and Rust. A changed comment beside a Go or Rust field is no change of code any more.
- **Rust: what a handler takes apart in its parameters has its type.** In `async fn show(State(app): State<App>, Json(order): Json<Order>)`
  the calls `app.db()` and `order.total()` had no link: `callers` left every such handler out, and a method that only handlers call was
  told dead. `(key, app): (Key, App)` and `Pair { a, .. }: Pair` count as well. Through a type of another crate, such as `State`, a call
  is possible and not sure, for its field is not known.
- **Go 1.27: a method with type parameters of its own is read.** `func (s *Shelf) Find[K comparable, V any](key K, or V) V` was
  left out with everything the parser took for a part of it. The method, its calls and what it gives back have their links now,
  so `s.Find("a", Item{}).Sell()` leads to `Item.Sell`, as does `s.One[Item](x).Sell()`, where the type is written. A local function named `make` no longer spoils its file either.
- **Python: a call of an object is linked to its `__call__`.** After `fail = Fail()`, `fail("...")` had no link, and neither had `self.check(x)` where
  `check` holds such an object or `make()(x)`, so `impact` on `Fail.__call__` named no caller. A call of a parameter or attribute declared
  `type[Cart]` is linked to `Cart`, and `self.Item()` to a class `Item` nested in the class. After `add = Cart().add`, `add(1)` is linked to `Cart.add`.
  A method that only a type checker sees (`if TYPE_CHECKING:`) is not what a call leads to: the method that Python runs is, where a base class has it.
- **A review no longer calls a variable a use of a method that you removed.** `untracked = files() | seen` was reported as "still uses
  `untracked`" when a method of that name went in the same change. A name that is only set or declared there is no use of it now, in every
  language that code-intel reads. All else is told as before.
- **Python: a field stands where its class names it first.** When several methods set `self.total`, its line and its default were by chance
  those of any of them, and could be others after each build. Existing graphs are rebuilt once.
- **Python: a type that is written with a variable uses the classes behind it.** After `Reply = Order | Item` a function with
  `x: Reply` used an outside module `Reply` that does not exist; now it uses `Order` and `Item`, so both know whom a change concerns. Also
  for `type Reply = ...`, `NewType`, the bound of a `TypeVar`, and through imports. A file in the syntax of a
  newer Python than the one that code-intel runs on (`type Reply = ...`, `def first[T](...)` on 3.11) is read in full, no longer only in part.
  Existing graphs are rebuilt once.
- **Rust: a call in the value of a `json!` map has its link.** `json!({"token": tokens.access(), "date": format_date(&day)})` had none,
  so `callers` and `impact` left the place out, and a function that is called only there could be told dead. It holds for every macro
  that is given `key: value` or `key => value`, also with a `match`, a closure or a map as a value.
- **The server and the explorer load a new graph once.** Now and then a running server read a graph a second time: any new time stamp of
  the file `CURRENT` counted as a new graph, also where it named the graph that was already loaded.
- **An edit no longer takes callers of overridden methods away.** A method that calls `super().invoke()` and `command.invoke()` has one
  stored link to `Command.invoke`. Where the first is surer, the link did not say that the second can run a subclass's `invoke`. So
  after any edit in the project the subclasses' methods lost this caller, until the next full build.
- **Rust follows calls on items collected into a vector with an inferred element type.** This also
  works for a vector inside a `Result` or `Option` when the iterator yields matching values.
- **Python: a name that is set anew many times no longer slows the build down.** Twenty-eight steps like `if a: x = x.f()` / `else: x = x.g()` in
  one function took a minute; now they take under a second. The work grows with the number of steps, not with all the ways through them.
- **Two agents that ask at the same moment both get their answer.** After an edit the second one could end with `FileNotFoundError` on a
  folder under `graphs/`: it looked into it just as the first one moved its new graph into place or cleared an old one.
- **A `try` that returns on every way no longer counts as one that goes on in TypeScript.** After `if (cached) { x = new B(); try { return load() } catch { return } }`,
  `x.open()` is surely a call of the class that `x` had before, for `new B()` cannot be seen there. Such a call was only a possible one of both.
  Existing graphs are rebuilt once.
- **No command on the docs pages and in CONTRIBUTING.md has a comment behind it, so a Mac's terminal takes it as it is written.**
  The zsh of a Mac takes `#` for a comment in a script only: typed or pasted, it hands the words behind it to the command. 70
  lines on 16 pages had one, behind a command or on a line of its own. Most of the commands then stop with "unexpected extra
  arguments"; others go wrong in another way. What the comments said is in the text now, or in a table. `docs/local-embeddings.md`
  named a command that does not exist, `code-intel update`; it is `code-intel build --incremental`.
- **The README and the quickstart do what they say for a new user.** They begin with `uv tool install --python 3.13 ...`, which brings
  its own Python: a new Mac has no `pip`, Homebrew's Python refuses `pip install`, and Python 3.14 is not accepted. The line that
  added the server to Claude Code by hand registered it for the wrong folder; `code-intel setup --repo click` does it right for all
  three agents. A command can be pasted into a Mac's terminal: what stood behind it as a comment is in the text now. Both pages show
  a real answer and say which calls it does not hold.
- **`code-intel callers bus.py:utc` finds the `utc` of that file,** as the tools do: `callers`, `impact` and `where` said "No symbol named
  `bus.py:utc`". `bus.py:Cart.low` works too, and the end of a path is enough. If the file has no such name, the answer says where it is.
- **`callers`, `impact` and `context` know the fields of a type.** `code-intel callers Cart.total` said "No symbol named `Cart.total`"; now it
  lists who sets the field, to what, and who reads it, each with its lines. `cart.py:Cart.total` finds it too, a bare `total` where nothing
  else has the name, and a field that the type has from a base or, in Go, from a struct that it embeds.
- **Rust: a name from an inner block is not used after the block.** `{ let o = Key; .. } o.id()` was shown as a call on `Key`,
  and after `if quiet { let close = 1; .. }` a later `close()` had no link, so a function that runs could be told dead. In
  `map.retain(|_, order| order.id() > 1)` the `_` counts as a parameter, so `order` has its own type and not the key's.
- **`code-intel dead` no longer calls the methods dead that React, Node or the browser calls on your TypeScript and JavaScript classes.**
  `componentDidCatch` of an error boundary, `componentDidMount`, `_transform` of a stream, `connectedCallback` of a custom element: nothing
  in your project calls them, so they were listed as dead, and what only they call with them. A method of a class that is built on one from
  outside of your project, or that `implements` a type of a package, now stays off the list, as it does in Python, and the reason names that
  base. Private methods are listed as before.
  - A class on a base that a CommonJS file gives as a whole (`module.exports = Model`, `const Model = require('./model')`) is linked to that
    base, as it was where the file exports the class by its name.
- **A build with the type checker that is stopped leaves no folder behind.** It could leave up to 40 MB in the temp folder each time.
- **Rust follows calls on a local type or import named `String`.** An explicit path to the standard
  string type still resolves independently.
- **"Who uses this class?" names every line, also where it is a type or is imported.** Asked who uses `Mail`, code-intel named the function `send` and the
  file that imports `Mail`, and no line. In Python each type in a header has its line and column now (`send`, at 9, 10, 11), also one
  in quotes, and so has each import that leads to a link in Python, TypeScript, JavaScript and Go, a second one inside a function, too. Existing graphs are rebuilt once.
- **With `--db` of another repository git is asked there, too.** `code-intel prepush --base BRANCH --db OTHER/.code-intel/graph.db`, typed
  elsewhere, looked for the branch in the folder it was typed in, and `callers` held OTHER's graph against that folder's `HEAD`. Now `--repo`
  stands for the repository that the graph is of, unless it is typed. `code-intel docs --db ...` reads the code and the history there, too;
  its pages still go into the repository one stands in.
- **A Go name that still means the same to those who use it is no longer called "removed but still used".** A Go name belongs to
  its package, which is all files of a folder: `type Order = Purchase`, `var Price = prices.Of`, the function in another file or
  one for each system keep every use working, in a program and in tests as well. The review took the old definition for gone, and
  the alias itself for a use of it. Each use is now asked for itself, so a name that stays on one system only, or as something
  else, is still told, and so is a method that a type loses while an alias keeps its name. With another
  signature, a call is told where Go surely refuses it: `Price(1)` still fits `Price(x int64)`, a variable of type `int` does not.
- **A question leaves the project alone.** Each one had git write `.git/index` again, so a `git add` or `git commit` at the same moment
  could fail with "Unable to create index.lock: File exists". And git started what the project's settings name: the program of
  `core.fsmonitor`, a filter such as Git LFS, a hook on index changes. A question does none of that now, nor does a build or the hook
  of a Grep.
  - What compares the open files (`detect_changes`, `diff-impact`, the explorer's changes, a report on a pull request, a review of
    uncommitted changes) leaves the index and starts no hook either. A filter runs there still, for only it can say whether a file that
    was touched is another one.
- **`code-intel status` showed the age of a commit as the speed of an update.** After an edit in a checkout whose last commit
  is two years old it said "commit → queryable p50 63411956.0 s". Now an edit counts with its build time only, and for a new
  commit the time runs from the moment it reached your checkout, by a commit, pull, switch or clone, until the graph has it.
- **Rust files that an inline module with `#[path]` brings in belong to their crate.** With
  `#[path = "."] mod with_ring { #[path = "api/crypto.rs"] mod crypto; }` in a test file, calls of the tested
  library's functions in `crypto.rs` had no link.
- **A file that is not there is named at once.** `code-intel review --description FILE`, `review --verify FILE` and
  `prepush --description FILE` first did all their work and then ended with a Python traceback when the file did not exist or was a
  folder. They say so now before they start, with exit code 2.
- **A build or a review of a TypeScript monorepo no longer goes through all folders of the project for each entry of a package.** With many packages or many
  entries that took up to most of the time.
- **What a released Go type loses is told.** The review told a removed function or type of a released Go package, but nothing
  when a method, a field, an interface, an alias, a constant or a variable went. It now compares what the package and each of
  its types offer before and after the change. A method that moved to another file, or that an embedded type still brings, is no
  break; one that an embedded type loses is one break that names each public type that had it from there. A name that goes on one
  system only is told with that system. A file with a syntax error, or an embedded type whose module is not on this machine, is
  named where it leaves the answer open. A folder
  that gets a go.mod of its own takes its packages out of the module that released them: told, unless that module asks for the new one.
- **Rust callers show methods used on function values.** A visible trait implemented for callable
  types can supply the method. A matching argument count gives a possible link because other bounds
  may still exclude the function.
- **Two questions at the same moment both get their answer.** After an edit, one question brings the graph up to date while another one may
  write its note beside it. The first could then end with `FileNotFoundError: .../seen.json...` and no answer.
- **`code-intel dead` calls fewer functions dead that a decorator hands on: those under a decorator of your own project, and the methods of a
  class that a decorator has.** `@task` that marks the function, makes an object of it or gives it to a helper: such a function was listed as
  dead unless the decorator stored it itself in a list or a dict. So was each method that nobody calls in a class under `@ray.remote` or
  `@plugin`, inherited ones too. Now they are possibly dead, and the reason names the decorator. They are still listed where the decorator is
  known to do no more than wrap: `@functools.cache`, `@dataclass`, or your own that is nothing but an inner function and its `return`.
- **Python: a call through another name of a function or class has its links.** After `Old = Order` or `insert = add` in a module, `Old()` and
  `insert()` had no link at all, in the file itself and through an import. Now `callers Order` names who writes `Old()`, and `Old` is a symbol
  that can be asked for: `callers`, `impact` and `sites` name who calls it, hands it on, writes a type with it or a class below it. Before, a
  variable of a module was a symbol only when its name was written in capitals, and a call of `OLD()` ended there. After
  `try: from fast import add as insert` / `except ImportError: insert = add`, `insert()` leads to both, not to the import alone.
- **Claude Code knows from the start what code-intel is for.** It showed the model only the names of our tools until it searched for them, so a
  question about the code began with `grep` and `sed`. `search`, `callers`, `impact` and `context` are there from the start now, with what
  each is for. Nothing has to be set up again. To have them deferred as before, set `"alwaysLoad": false` for the server in
  `.mcp.json` (Claude Code 2.1.287 or later).
- **A question that builds the whole graph again brings every edit in.** In a project with Go, Rust or another language whose update takes
  longer than a question should wait, an edit there is told and left out. It was left out, too, where the question built the graph anew
  anyway: after a new version of code-intel, or after an edit of `.code-intel.toml`. And from then on each answer said that these files
  had changed since the graph was built.
- **After `code-intel setup` answers no longer end with "AGENTS.md changed since the graph was built".** You build the graph and run setup, as the
  README says, and from then on every answer said so, and told your agent to build again. Setup writes its rules into `AGENTS.md`, which the graph had
  read before. Now every form of setup ends by bringing the graph up to date, as long as an update takes: 3 to 15 seconds in four projects. While a
  build runs it leaves the graph alone and says so. An edit of your own to that file is still told. The rules that setup writes are also no longer
  taken for what your project is about, as they were in an `AGENTS.md` that held nothing else. Existing graphs are rebuilt once.
- **Go: `x.(Closer)` no longer counts as a use of what x's own interface asks for.** With `x` a `Loader`, the line was listed as one that a change of
  `Loader.Load` breaks. Go asks that of a type, `x.(*File)`, and of an interface nothing. The same for each case of a type switch. Where both interfaces
  ask for a method of one name, the line is named as a possible one, since `go vet` refuses two shapes of it.
- **Python: a call on a value that may be one of several is linked to each that is known.** `(a or b).run()`, a parameter
  declared `A | B`, an entry of a `dict[str, Cart | None]`, `if (m := find()): m.go()`, and an attribute that one method sets to a `Cart` and
  another to a value of no known type: `callers` and `impact` left these calls out. Each class that is known has a possible
  link now. After `if isinstance(x, str): return` x is no text, and `isinstance(x, (A, B))` is read. **Fewer wrong links:**
  where another method gives the attribute a value of no known type, and for `x.split()` on a `str | Text`, the link was
  certain; it is possible.
- **An edit of a TypeScript file that uses a class with a getter and a setter of one name is an update again.** Since both are symbols of
  their own, each such edit built the whole project anew. The answers were right, but they took as long as a first build.
- **"Who uses this function?" names who hands it on in TypeScript.** `chunks.map(check)`, `core.save.bind(core)` and
  `const table = { check }` reference the function they name, so `callers` and `impact` reach who names it.
  Existing graphs are rebuilt once.
- For contributors: the tests of what a command means where it is typed no longer start a new Python for each command, only
  where the program itself is tested.
- A test's server no longer goes on watching its graph after the test: its warning could land in the log of another test, which failed.
- **`context` no longer shows the first half of a function as if it were all of it** when the file has a syntax error of three kinds: a
  `}` too many in a TypeScript method whose next lines begin with `this.`, a line of Python left at the margin in the middle of a function,
  such as `import pdb; pdb.set_trace()`, and a `{` of Go on a line of its own. It names the line with the fault, and that is the line
  itself now, not the first one of the function around it. The signatures above a TypeScript function that has several are shown with it.
- **Go: who depends on a method no longer lists the places that hand another type over.** `write(YAML{})`, where `write` takes a `Render`, was listed for
  `JSON.Render` and every other type that fits, though only a `YAML` can be in there. `impact`, `callers` and `trace` name it now for `YAML.Render`,
  and for the interface's own method, whose shape the place needs. A value that comes as an interface still leads to each type that fits.
- **`query` shows the ranks and the processes of its results wherever they are asked for.** With `include=["all"]` the place in the
  list and the rank in each index were missing beside the snippets. With `["process_groups"]` the processes were missing as soon as
  the results lay in a backend and a `frontend/` folder; they are sections within each now, and a line says so when no result
  belongs to one. "Results are grouped by process" stood above plain lists, too, and now only stands where they are grouped. A
  result's number is its place in the whole list everywhere.
- **Python: the files that pytest is told to read hold tests.** `python_files = ["testing/python/*.py"]` makes these files test code where
  pytest collects something in them, inside `testpaths` where the project has any, as in a file named `test_*.py`. With `python_files = *.py`
  the functions and classes are tests that have the names pytest looks for (`python_functions`, `python_classes`), and each `TestCase`.
  Before, such tests were called dead code.
- **Rust counts `_` and `..` in a tuple pattern.** After `let (_, b) = pair;` a call on `b` was linked to a method of the
  first element's type. Behind `..`, and in `for (_, x) in items.iter().enumerate()`, such a call had no link.
- **`code-intel dead` no longer calls your migrations, entities and jobs confirmed dead:** what a package loads from a
  folder, a glob or a file that the project gives it is used, as `up` and `down` of a migration for Umzug, Kysely or
  Knex, the entities of TypeORM, the routes of `@fastify/autoload` or the file of a BullMQ worker. No package is known by
  its name: the project's own code says which files it gives away, and the reason names the place.
- **An agent that asks the server who calls something hears of every use of it.** Of a class that is only used as a type, of a React hook and of a
  component the tool `callers` said "0" and "No calls to it were found", while `code-intel callers` named their users. The tool gives both lists now.
  - Who runs it: a component that renders it or uses the hook is a caller, too, and the callers of a class are those of its methods as well
    (`ship [use.py:4] (Function) at 5, calls send`), after those that call the class itself.
  - Who refers to it in other ways, each with its lines: `4 refer to it in other ways: 1 imports it, 2 use it as a type, 1 uses it as a value`.
    This line stands there also when 50 callers fill the answer.
  - The command names two more, as the tool does: a method that makes one of its own class, and in Go, Rust and C a function that calls itself.
- **Python: a call on what another call gave back is linked in more places.** After `self.stream = env.open()`, where `env` is a parameter with a type, and
  after `reply = await client.get()`, calls on `self.stream` and `reply` had no link.
  **Fewer wrong links.** A method is looked up in the base classes in Python's own order, also through `super()`. A class method without a return
  annotation gives what its body returns, not always its own class. A value that is an object of one of several classes gives a possible link to the
  method of each; it had none, or one that passed for certain. A property that a subclass replaces by a plain value is not linked where that value is
  read. `isinstance(self, C)` counts for calls on `self`.
- **A TypeScript getter runs where it is read, and a setter where it is written.** `box.size` leads to `get size()`, and so do
  `box["size"]` and `const { size } = box`, so `callers` and `impact` of a getter name who reads it. A getter that an
  abstract class declares is a symbol. A getter, a setter and a static member of one name are three symbols, not one.
  Existing graphs are rebuilt once.
- **A half-written line takes no function out of the answers any more, in any language.** An open brace, bracket or string above a
  function in TypeScript, JavaScript, Go, Rust, Java and others put the functions below it out of the graph until the line was finished.
  Now such a file stays as it was when it could be read last, and the answer names the line. An error that takes nothing away holds
  nothing up. `code-intel build --incremental` does the same; `code-intel build` reads what is on the disk.
- **`code-intel dead` no longer calls the default export of a plug-in confirmed dead:** a file that code loads by a path
  with a computed part (``import(`./plugins/${name}.ts`)``, `require(path.join(__dirname, "plugins", name))`), by
  `import.meta.glob` or by `require.context` is used. Where nothing says which file a load means, a default export that
  nothing else uses is possibly dead, with the load in the reason.
- **A build or a review of a TypeScript project with Apache licence headers no longer parses every file in search of Express routes.** A file counted as soon as
  its text contained "express", as "either express or implied" does. Now it counts when it imports one of the packages, or reads a type such as `Router`,
  wherever that comes from. Routes in files that import the package by a path, as the examples of koa-router do, are found, too.
- **Python: a name under a decorator is what the decorator makes of it.** After `@command() def cli(): ...` in click's own code and tests,
  `cli.make_context()`, `@cli.command()` and `cli.add_command()` had no link, so "who calls `Command.make_context`?" left them out. Now the
  type that the decorator is declared to give back is read as it is written: `Command | Callable[[F], Command | CmdType]`, the class handed
  over in `@command(cls=Group)`, and through decorators that give back what they get (`@option(...)` above `@command()`). It helps every
  project that writes such a decorator. Existing graphs are rebuilt once.
- **A review of a TypeScript, Go or Rust change also shows the model who uses what changed.** `code-intel review` puts lines from
  outside the change beside it, so that the model can check the callers. It did so for Python alone, and there it showed the first
  forty lines by the alphabet: often imports, or those of a name that stands everywhere. Now every language that code-intel reads has
  them. A changed function, class or type is shown with every line that names it, whole, but for comments and imports; those that take
  the least room come first. For one that there is no room for, the model is told on how many lines it stands.
- **Python: who uses a class as the type of a field or a variable.** `customer: Customer` in a dataclass had no link to `Customer`, so a change
  of `Customer` did not reach `Order`. So had no annotated variable, and no function inside another. Existing graphs are rebuilt once.
- **Python: a file with very many imports in functions no longer takes long.** 1,000 functions that each import one name took 14 s to
  build and take 0.3 s now; the time grew with the third power of their number.
- **Python: `import shop` and then `shop.auth.Token` finds the class, also where the package never names `auth`.** Python puts a module there
  when a file loads it, as `requests.auth` after `import requests`. Calls, base classes and types written so have links now, where a file of the
  repository loads the module.
- **Python: a class named through its module, `shop.views.View` after `import shop.views`, is found everywhere.** As a base class, a
  parameter's or a result's type, in `isinstance`, and before `.make()` it had no link; only a direct call `shop.views.run()` had one.
  A parameter whose default names a module (`def run(kit=kit)`) may be that module: the link is possible, as a caller can hand in another.
- **`code-intel dead` no longer lists `from tools import find as __getattr__` at the top of a module as an unused import.** Python itself reads
  that name, and `__dir__`, when somebody asks the module for something that it does not have. Without the import that ends in an
  AttributeError.
- **Python: a function that imports a name itself uses that one.** With `from shop.b import price` at the top of the file and
  `from shop.a import price` in the function, its call led to `shop.b`, with certainty; and two functions that imported one name from two
  modules had no link. An object is followed out of such a function, too: what it returns and what it keeps in a field.
  Existing graphs are rebuilt once.
- **A review no longer calls a function gone that moved and that its old file still gives** (`export { price } from './prices'`,
  `export * from`, an index file, `module.exports`, an alias such as `@/`, and `pub use` in Rust). Each use of it was reported as an
  error, though nothing fails. A use that finds nothing any more is told as before.
- **"Who calls this method?" names the callers through an interface or a base class in TypeScript and JavaScript.** With
  `class Fast implements Router`, `router.add(route)` on a `Router` may run `Fast.add`. `callers`, `impact` and `trace` of `Fast.add` name
  that caller now, as possible and with `Router.add` as the way there; before, they left it out. Existing graphs are rebuilt once.
- **A class that is used through one built on it is no longer called dead, and neither is a method that runs for an interface.** In TypeScript and JavaScript, with
  `class Sub extends Live`, `new Sub()` and `function start(j: Job) { j.run() }`, `Live` and `Live.run` stood on the list of dead code. A class that is used
  uses what it is built on now, and a method is linked to the one it takes the place of. Existing graphs are rebuilt once.
- **A Python file that was committed with a syntax error is treated right.** One that is meant so, as test data, is not named in every
  answer any more. One that somebody committed unfinished keeps its functions in the answers until it is mended, also when other files
  change in between, and the first answer after the commit names it.
- **`code-intel dead` no longer names an app factory that a Python string starts.** `wsgi_app = "shop.web:create_app()"` in `gunicorn.conf.py`
  gives the server the function `create_app`. With the `()` behind it the path was not read, and the function was listed as confirmed dead.
- **The command that code-intel prints for an optional part works where code-intel is installed.** It said
  `pip install 'code-intel[intent]'` or `pip install 'fastembed...'`. code-intel is installed from its repository, not by its
  bare name, so that command did not install it. And after `uv tool install` your `pip` belongs to another environment. Now
  the command names the environment that runs and only the missing packages. For `uv tool` it repeats your installation, with
  its version and all you added to it, plus the missing package. Where that has an address that can hold a password, it asks
  you to repeat your own command and names no address. Local search also works on Python 3.13.
- **Rust follows calls through functions and methods created by local macros.** A macro that
  writes a getter returning `Item` now lets `getter().price()` reach `Item::price`.
- **A removed Go function is called a break for others only where a release promised it.** Go lets any module import a
  package outside `internal`, so the review took every exported function for public API, also in a program that nobody
  imports. It now asks the module's stable releases, by Go's own rule: a tag from v1 on that is no
  pre-release and whose go.mod names this module. The highest one from before the change counts, on whatever branch its tag
  stands, and each one that lies inside the change. A change that gives the module its next major version (`/v2`) breaks
  nobody. Where a clone does not hold the releases, the review says that it could not tell, and why.
- **In the middle of an edit a Python file keeps its place in the answers.** While it had a syntax error, a question took all its
  functions out of the graph: `callers`, `impact` and `context` said that there was no such symbol, or no caller. Now the answers have
  the file as it was when Python could read it last, and name the line that cannot be read.
- **Dead code: "dead" is said only where there can be no use that the repository does not show.** A function under `@nox.session`, a method
  that Python itself calls, Sphinx's `conf.py` and the public methods of Flask were called dead with confidence 1.0. They are alive now, or
  suspected with the reason. Existing graphs are rebuilt once.
- **`code-intel dead` says how it looked for uses in Go, Rust, C and C++.** The evidence of a dead function there read
  "name reads not collected for this language", as if nobody had looked. Each use is resolved to the definition that it
  means, which is the stronger proof, and the evidence says so now. A language plug-in from outside that traces calls and
  does not say that it finds the other uses gets no verdict any more.
- An update keeps the calls and base classes of a class that a Python file imports under two names (`from shop import Box`
  and `from shop import Box as Default`). It lost those of one name until the next full build.
- **Rust follows calls on the result of `.await`.** When a future and its output both have a method
  with the same name, callers now point to the method on the output. Awaiting an async function
  once keeps its declared result, even when that result can be awaited again.
- **An unused class is listed as dead code also when it implements something.** In Python, TypeScript, JavaScript and Go, a class that implements a protocol
  or an interface counted as in use for that alone, and so did a method that implements one of theirs. Now such a method lives as long as something uses its
  class or a class built on it, and what a class implements says nothing about whether anybody uses it.
- **git no longer shows `.code-intel/` as a new folder of your repository.** After a build it stood in `git status`, and
  `git add -A` took the graph along. Now the folder has a `.gitignore` of its own, as `.venv` has. One that you put there stays
  as it is, and a folder that you name with `--db` gets none, unless it is called `.code-intel`. A folder from before gets it
  with the next build that has something to do.
- **A test that a pull request's text names is looked for as pytest reads its name.** In `tests/test_cart.py::TestCart::test_total` the file, the
  class and the test are each looked for in what stands before them, and `*` and `**/` stand for any letters and folders. Before, any test
  of the last name in any file was enough, and for `test_go_*.py` the report said that a test `test_go_` is not in the repository.
- **`code-intel review` and `code-intel pr` read two kinds of import as Python does.** A function that moved and is imported back only
  under `if TYPE_CHECKING:` is not there when the program runs: whoever imports it from the old file is reported now. And where
  a library's function takes the place of a project's own (`from json import dumps`), that import line is no longer reported as a
  use of the removed one.
- **A change from or to a commit without files is reviewed.** Where a repository begins with an empty commit, `code-intel review` of the
  commit after it ended with a Python traceback. And a file marked `export-subst` is reviewed as it is stored, without the commit's id in it.
- **`tests-for` runs JavaScript and TypeScript tests the project's own way.** It printed a command for vitest or jest, also where
  the project tests with node, mocha, bun or a runner of its own. Now it is the project's `test` script. The chosen files are named
  only where the program that gets them takes test files; elsewhere a file with `node:test` runs by itself, or the line says that
  the whole script runs.
- **A test file that a pull request's text names is looked for as a file.** For `test_cart.py` or `code_intel/tests/test_cart.py::test_total` the
  report looked for a function `test_cart` and said that the test is not in the repository, although the file was there.
- **A function that is defined inside another is looked for only there.** When one was removed, the report said that every other thing of its
  name still uses it (`package.types` for a function `types` inside a method).
- **Go: "where is this type used?" names every line.** A function that named `Order` in lines 12, 15 and 30 was told with line 12 alone, as if
  that were all. `callers`, `impact` and `context` name all of them now, and so they do for a value that is handed over as an interface in
  several places. Where one of these places is sure and the first is only possible, the answer is sure.
- **"Who calls this, and where?" names every place in TypeScript and JavaScript.** The graph held one link from a function to another, with the line on
  which its first call starts. Each call, JSX tag and hook has a link of its own now, and the uses of a constant have one that holds them all, each with
  the line and column of the name that is written there. So `goods.price(2) + shipping.price(2, 3)` are two places on one line, and in a chain over
  several lines each call has the line of its name. A component that is both written as a tag and called keeps both, and a constant that is called and
  handed on (`run(); show(run)`) is named at both places. A constant says where its value uses another symbol (`const TOP = LIMIT + 1`). Existing
  graphs are rebuilt once.
  - **A constant that comes through a package entry whose source is only a guess is shown as possibly used,** as a call on that way already was.
- **"Who calls this, and where?" names every place in Java.** Where a method calls another one several times, the graph held one link with the line of the
  first call and a count. Each call has a link of its own now, with line and column. Existing graphs are rebuilt once.
  - **Precise mode tells apart two calls on one line.** In `add(1); add(2L)` each call leads to its own overload now. Before, a wrong link of one of them
    stayed when the other call on that line was right. This holds for every language whose links say the column, Python too.
- **"Who calls this?" names every line of the calls, not only the function they are in.** A function that calls `price` in three
  lines is one caller with three places: `order [shop.py:4] (Function) at 5, 8, 9`. The graph kept one place of them and threw the others
  away, and `callers`, `impact` and `context` showed none.
  - `callers`, `impact` and `context` name them, as commands and as tools, and `trace`, `pack`, `sites` and the Grep hook know them all.
    With `--json`: `called_at`, a list of `[line, column]`, or `[line]` where the column is not known.
  - What a change breaks comes with them, too: `diff-impact`, the pull request comment and the tool `diff_impact` say at which lines a
    caller outside the diff calls what changed, and a removed name comes with the lines that still use it, not only the first of each file.
    The explorer page shows them for a path, an impact and a change.
  - `callers` in the terminal also lists what refers to a function in other ways. A Python function that calls it and hands it on
    (`price(1); show(price)`) stands in both lists now, each with its lines. Before, the second use was left out.
  - Of more than ten lines the first ten are shown, and how many places there are. A place that is only possible says `(uncertain)`.
  - A call through a Go interface has its lines, too, for each method that it may run: `at 16, 17 (possible, through Store.Load)`.
  - This change does it for calls in Python, Go, Rust and C.
  - Your next build or question reads the repository anew once.
- **`code-intel dead` no longer calls the exports of a TypeScript or JavaScript module dead when other code takes the
  module as a whole:** `import * as schema from "./schema"` and `drizzle(db, { schema })`, `Object.values(all)`,
  `all[key]`, `{ ...all }`, `Object.values(await import("./x"))`, also through an index with `export * from`. And a
  function that is only exported by a line of its own, `export { total }`, and that no other code names is listed
  again. A member name written with an escape (`cart["t\u006ftal"]`) counts as that name.
- **`code-intel dead` no longer names the Rust functions that a macro hands out of the crate.** Tauri commands, what PyO3, napi-rs, wasm-bindgen
  and UniFFI export, the Rust side of a cxx bridge, Anchor instructions, and the resolvers and handlers of async-graphql, zbus and
  poem-openapi are called from JavaScript, Python, C++ or by a framework, so no Rust code calls them, and they were listed as confirmed
  dead: 102 of the 136 in Tauri's own plug-ins, 758 of the 850 in napi-rs. The macro is known by the crate that it comes from. A function with a macro
  that code-intel does not know is listed under "possibly dead", with the macro as the reason; `#[tracing::instrument]` and others that leave
  the function to the crate change nothing.
- **TypeScript and JavaScript: what an npm package gives its users is not called dead.** A method of an exported class that nothing in the
  repository calls was "confirmed dead", though whoever installs the package calls it. What can be reached from the entries of a
  `package.json` (`exports`, `main`, `module`, `types`) is alive now, also where these name compiled files that are not in the
  repository, and so are the members of each class that such a package makes objects of, but for the private ones. A `"private": true`
  package gives nobody anything, and what no entry leads to is judged as before.
- **The explorer's browser tests open no window on a Mac.** Run with another `HOME`, their Chrome asked for a keychain that is not
  there, a macOS window came up for each one, and the tests waited for it until they gave up.
- **`code-intel dead` no longer calls the `proxy.ts` of a Next.js 16 app dead.** Next.js runs it for the requests that its `config`
  selects, as it ran `middleware.ts` before the file was renamed. A file that a Dockerfile copies to a place where Next.js looks
  (`COPY docker/proxy.ts ./src`) counts as standing there, and so do pages, layouts and routes that are copied in.
- **A request whose options may change after they were written is no longer linked as certain:** with `const init = { headers }` and
  `init.method = "POST"` below it, `fetch("/items", init)` was linked to the route for GET. Now both routes are possible. The same goes for
  options, base addresses and paths in an object that is handed to another function.
- **`code-intel dead` no longer calls TypeScript and JavaScript code dead that is used without a call:** a function
  that is passed on, put in an object, exported by name or written as a tag, a member that is read
  (`module.operations` after an `import()` of a computed path), a getter, an override that its base calls, a default
  export that another file imports under a name of its own. "Confirmed" promised that no other code names the symbol,
  and for these languages nobody had looked. Existing graphs are built once more, by the next build or update.
- **A TypeScript or JavaScript function that calls itself is no longer linked to another one of the same name.** In `const use = function f(n) { return f(n - 1) }` the
  call led to a different `f` of the file, as certain. The same held for a class written as a value, and for what a `namespace` exports: inside it, its own
  `f` is meant and not the one around it. Existing graphs are rebuilt once.
- **A TypeScript or JavaScript field that a class sets more than once stands for each value.** With `this.store = new Shop()` in the
  constructor and `this.store = new Order()` in a method, `this.store.save()` was linked to `Shop.save`, for certain; both are
  possible links now. A field that only another method sets had no link and has one, and in `this.store = store` the parameter
  counts, not a `store` of the file. Existing graphs are rebuilt once.
- **Rust callers now name the file that invokes a macro in a module, trait or impl.**
  The file appears once per macro, however many times it invokes that macro. An export
  from another crate needs an import before an unqualified call can reach it.
- **The explorer's dead-code list names everything that it counts.** Over the whole graph it listed only communities of three and more,
  so in a small project it said "2 confirmed dead" above an empty list, and it stopped at 200 communities. What is in no such community
  is listed by name now, with its file, line and reason, and a click selects it.
- **`code-intel explore` shows all of the graph on its first view.** A small project opened on an empty sky and "No communities in this
  graph yet. Run `code-intel build` first", though it had just been built: only communities of three and more were drawn. What is in
  none of them is drawn now, too, by name with its file and calls, or as the files or folders that hold it when there are more than 80.
  A graph without a function or class says what the build looked at and why nothing came of it.
- **Communities and TypeScript nodes no longer depend on one project's folder names.** A community of files below a folder
  named `example/services` was named without it, and so missed the description in that folder's AGENTS.md. TypeScript
  nodes below `packages/app/src` carried a `layer` (L0 to L8), of which only the search text of components and hooks
  took a word such as `L5`; it is gone. Existing graphs are rebuilt once, by the next build or update.
- **Python with the type checker: one that was killed takes no link away for good.** A checker that the system ended while it worked, or a full
  disk, left links out without a word or stopped the build, and they stayed away until somebody edited a Python file. Now the next command asks
  it again, also when nothing was edited.
- **A call through a variable leads to what the variable holds at that place.** After `run = first`, `run()`, `run = second`, `run()` both
  calls were linked to `second`, with certainty, and `first` had no caller. Each call has its own link now. Where a branch, a loop or a
  parameter leaves several choices, there is a link to each function that is named there, marked as possible. And a name that a `match`, a
  `with` or a `del` binds in a function is the function's own: a call of it is no longer linked to a function of that name elsewhere in the
  file.
- **A chain of Python calls has the same links however its lines are broken.** With `q` on one line and `.keep(1)` and `.keep(2)` on
  the next ones, or a comment between them, the second call was in no answer: not in `callers`, not in `impact`, not in the review.
- **`code-intel review` checks a call when any of its lines changes.** Take one argument out of a call that is written over several
  lines, and nothing was said, since only the line on which the call begins was looked at. Now the whole text of the call counts. What
  changes on the inner lines of an argument that is itself written over several is that argument's own.
- **`code-intel review --reach --peers` prints the review again.** Asked for both, it ended with `KeyError: 'peers'` in place of the review
  as soon as the change called a function of the project, after the model had answered. Only `--format json` worked. The facts about the called
  functions stand once, at the start of the code around the change.
- **`eval/retrieval/run.py` works after a normal build again.** It looked for the search indexes in `.code-intel` itself, but a
  build publishes them in `.code-intel/graphs/<revision>/`, so the command behind the published search numbers ended with
  `FileNotFoundError`. `eval/retrieval/fetch_repos.sh` kept an index that an old version had left there; now it builds its three
  projects at every call, so the numbers belong to the version that is measured.
- **A TypeScript function written in an object that a variable holds is a symbol, and its calls are linked.** After
  `export const book = { seal() {...} }`, `book.seal()` in any file, `const { seal } = book`, `const f = book.seal` and `this.seal()`
  in another method of the same object lead to `book.seal`. `this.go()` in a plain function inside a class leads to
  the class's `go` only where the code gives it that `this`, as with `.bind(this)`. Existing graphs are rebuilt once.
- **Adding lines above repeated definitions no longer makes review report a rename.** Rust, Java, Kotlin, C and
  C++ now number those definitions in file order. Removing one still shows up in review.
- **`code-intel review` no longer calls a right Python call broken because another call of that name is on its line.** In
  `goods.price(2) + shipping.price(2, 3)` a change to one `price` was held against both calls. Each link of a call in Python code now
  has the place of its own call, and the review looks up that one. The first build after the update reads the repository anew.
- **`CODE_INTEL_EMBED_MODEL=off` turns the local model off for searches, too.** It kept a build from embedding, but a graph
  that had been built with the model was still searched with it: the server took the model's name from the graph and never
  asked the setting. Without `off` the same graph is searched by meaning again. With `off`, a graph that also holds a Gemini
  index is searched with Gemini, where the `embeddings` extra is installed and its credentials are set.
- **Python: a method whose name is given to its own object has a user.** `self.call_method("_render", ...)` in Jinja had no link to `_render`,
  nor `self.helper("_saferepr", ...)` in pytest one to the function beside the class. Both were called dead. `callers` and `impact` show such
  a call now as a possible use (0.6).
- **Python: who uses a class as a type, however the type is written.** `"Order"` in quotes, `t.Optional[Order]` after `import typing as t`,
  `shop.Box[Order]` and the arguments of a `Callable` had no link to the class. A private class that is a type only in quotes was dead.
- **A review tells every problem that the model finds.** The question asked for ten at most, so a change with more real
  problems lost the others, and nothing said so. There is no such number any more; `--max-issues N` still sets one.
  With an API key, an answer may now be as long as the model can write; 8,000 tokens ended the review of a change with
  many problems.
- **A review of a change with many functions starts sooner, and a large project no longer ends it.** `code-intel review` searched the
  whole project once for each changed Python function, to show the model who calls them. The searches for what still uses a removed
  name, for the uses of a changed field and for the documents that name a function tried each name on every line: with Apple's git, 80
  names in a project of 6,000 Python files took over two minutes, and then the review ended with an error. Now one search finds all
  names: there in 1.3 seconds with Apple's git and 0.22 with Homebrew's. With git's setting `submodule.recurse` on, a
  review of open edits showed the model no callers at all; now that setting changes no search.
- **A link that leads out of the project no longer ends a review.** Where git holds a symbolic link to an absolute path, or
  past the top of the project, `code-intel review main...HEAD` with Codex (the default) or `--backend claude-agent` ended with
  "the model review failed" before any model was asked. The model now gets the project without such links. Files in Git LFS
  are given as git stores them, their pointers: they were fetched before, and the review failed where that was not possible.
- **Python: a method that stands in an `if`, `try` or `with` of a class body is a method.** It had no symbol, so nothing could be asked
  about it and its calls were the class's. The same for a nested class and an attribute's type, for example under `if TYPE_CHECKING:`.
- **A TypeScript import of the project's own build leads to the source.** Tests that run against the build
  (`import { run } from "../dist/index.js"`) had no link to the code they test, because nobody commits `dist`. The output folder
  is read from the package's `tsconfig.json` or `package.json`. Existing graphs are rebuilt once.
- **A TypeScript or JavaScript variable that is set again stands for what it holds where it is read.** After `let x = new Shop();
  x = new Order()`, `x.save()` was linked to `Shop.save`, for certain; now it leads to `Order.save`. Where only some runs set it
  again, in a branch, a loop or a function that something else calls, both are possible links. A variable that is declared first
  and set later, `let app; app = new App()`, had no link and has one. Existing graphs are rebuilt once.
- **Python: a call on a value declared as a base class reaches the methods of its subclasses, wherever the type stands.** For
  `load() -> Store`, `load().save()` led to `Store.save` only, so nobody seemed to call `Disk.save`. The same held for a field, a
  property, an item of a list, a loop and a chain; only a parameter had both links.
- **A line added above a TypeScript function no longer renames it.** Where a name stands more than once in a file, the id of each
  further symbol held its line, `run#75`; it holds its turn now, `run#2`. So a comment at the top of a file changes no symbol below it, and an update
  leaves their links alone. Existing graphs are rebuilt once.
- **`code-intel review` no longer calls a correct call broken where a class stands in an attribute or behind a `try` in another
  file.** With `kind = Till` in a class, `self.kind.add(till, 1, 2)` was reported as a call that would raise `TypeError`, since
  the class was taken for an object. The same went for `super()` in a classmethod. The review now follows a name to what it is
  bound to: in the same file, in another one, or in the body of a class.
- **A stopped review leaves no process behind.** With `CODE_INTEL_REVIEW_AT_ONCE=1` a review builds its two graphs in two processes. When
  the review was stopped in the moment in which one of them started, or twice in a row, one could run on by itself. Both now end with
  the review.
- **`code-intel review` no longer calls a true description untrue because the word "removed" is in it.** "The description says `X` is
  removed, but it is still there" now needs a sentence in which the change itself removes `X`, such as "Remove `X`" or "This change
  drops `X` and `Y`". A sentence about what a command deletes, what a message said or what was so before is no such promise.
- **A long change is read whole.** The model that reviews got the first 60,000 characters of the diff, and the one that checks its
  issues 30,000. The rest was left out without a word: behind a changed lock file, that could be your own edit. The model now gets as
  much as it can hold, and a longer change is read in parts, four at a time. Only lock files,
  files marked as generated and the end of a single line longer than a part can stay unread, and the notes name them. When the model gives no
  answer for a part, the review names the files that nobody read, says `incomplete` and ends with 2: it never passes as
  "No issues found".
- **Graphs of several projects can lie in one folder.** With `build --db graphs/one.db` and then `--db graphs/two.db`, a question on
  `one.db` got the search, the project and the settings of `two.db`, and `build --incremental` built everything again. Each name
  has a folder of its own now, `graphs/one.db.code-intel/`. `graph.db`, the default name, stays where it is.
  - Graphs that are there are found, and the next build moves them.
- **A symbol that live code only refers to is not reported as dead.** A constant that a function in use reads, or a function
  that is only passed on, was reported dead, though the graph has a link from its reader. Existing graphs are rebuilt once.
- **`code-intel review` no longer says that a Python function is gone where it only moved.** After a move, the old file often
  imports the function back, sometimes under its old name (`from shop.prices import price_of as _price`). Every use was
  reported as an error: "was removed but 8 reference(s) still use it". The review now looks up what each name leads to, and
  leaves out a use for which it finds a definition. Other languages are reported as before.
- **`code-intel review` works in every folder of a repository.** Typed below the top folder, it stopped with "is not a git
  repository". It now reviews the whole change, as it does at the top; `review-context` and `review-blast` do so too. Where a folder
  is in no repository, or git does not open it, the error has git's own reason.
- **An answer that cannot be read is no longer taken for a clean review.** When the model's answer was cut off, was plain
  prose or held no list of issues, `code-intel review` said "No issues found" and ended with 0, also with `--fail-on`.
  Now it ends with 2 and shows how the answer ended. An empty list is still an answer: the model found nothing. The same holds
  for the older `--llm` pass, also when the answer reached its length limit.
- **`code-intel review` without the graph reads changes that are not committed yet as they stand.** With `--units
  --no-graph-context` it reviewed an empty new side without a word, and with `--package-contracts` it stopped with a traceback.
  `--plain` looked for callers in the last commit, not in your edit. Lines are now counted as git counts them there, also in a file
  with a form feed.
- **`"shop.cards:charge"` is linked to `charge`.** Python: a function or class that is named in a string as `module:name`, as entry
  points, plug-in tables and `pkgutil.resolve_name` take it, has its link now, as `"shop.cards.charge"` had. So `callers`, `impact`
  and `tests-for` see who names it.
- **A definition that is named only by its path in a string is not called dead any more.** Python: `{"card": "shop.cards.charge"}`,
  as settings, plug-in tables and lazy imports write it, had its link to `charge`, but the dead-code check did not count it.
- **A review by Codex thinks equally hard for everybody.** `code-intel review` did not say how hard `gpt-6.3-astra` is to
  think, and codex then chose: `medium` with a ChatGPT login, `low` with an API key or when its list of models came late.
  Now the review and the check ask for `medium` by name. A different Codex model keeps its own effort.
- **`code-intel review` no longer reports a call as broken when it takes a method from its class.** After
  `add = Till.add`, the call `add(till, 1, 2)` gives `self` itself, the usual way to wrap a method in a test. The review
  left `self` out of the count and said, as an error, that the call would raise `TypeError`. The same went for a class
  under another name (`from shop import Till as Desk`), one read from its module (`shop.Till.add`), a subclass, and `cls`.
  A class with a decorator of your own is read the same way: the review looks at what the decorator returns.
- The commands print a path with brackets, such as `app/[slug]/page.ts`, as it is. The part in brackets was read as a text
  style and left out, so the path named no file.
- **Python: a change names the function that uses a dependency, not only its file.** `def read(db=Depends(get_db))`,
  `db: Annotated[Session, Depends(get_db)]` and an alias of it, `db: SessionDep`, gave `get_db` no caller and no user, so
  `impact get_db` named no route of a FastAPI project. What a decorator is handed, as in
  `@router.get("/", dependencies=[Depends(get_db)])`, was credited to the file alone. A function or class now depends on
  what its defaults, annotations, bases and decorators call and are handed.
- **A `require` inside a function links the file it loads.** Only `const x = require('./m')` at the top of a file was read.
  Now every `require` and `import()` with a fixed path counts, also in backticks, and so do the names taken from it, as in
  `require('./m').a`. In Yarn's own repository, 208 more
  calls have a certain link, nearly all of them in its tests. Existing graphs are rebuilt once.
- The `tests-for` guide and benchmark notes now distinguish file selection for JavaScript and TypeScript from
  the coverage measurements for Python.
- **Every build and every update writes a new database file.** An update changed rows in a copy of the last `graph.db`, and a
  full build could empty such a copy and fill it again. What was deleted stayed in the file, so it grew: ours had 2.2 GB
  where a new one has 66 MB. In some of these files an update could end with a segmentation fault. There is nothing to do:
  your next build is a full one, also with `--incremental`, and replaces the old file. A small update takes a little longer.
- **A link is "possible" only where its own import is a guess.** Where one file imported a package of the repository by a
  compiled entry whose source nothing names, all links into that package from outside became possible ones, also those by
  the path of the file, which are certain. Which links were marked could also depend on the order of the files. In a file
  that imports the package both ways, they stay possible. Existing graphs are rebuilt once.
- **A method that an abstract TypeScript class declares is a symbol, and calls through the class lead to it.**
  `abstract class Report { abstract print(): void; end() { this.print() } }` had no symbol for `print`, so the call in `end`
  led nowhere, and nobody was shown as its caller. In Yarn's own repository, 578 of the 684 calls to such methods have a
  link now, and none had one before. Existing graphs are rebuilt once.
- **A frontend call links to its route when the two are written differently.** Only addresses that begin with `/v1/` or
  `/v2/` were linked, and only to a route whose path was the same text. Now `/api/items` is too, `/items/` for `/items`, and a
  route that serves every method. Where part of the address or of the route could not be read, up to three routes are linked
  at 0.6. An unread base address before a `/v1/` path was partly taken for nothing and gave 0.95 or 0.85; it gives 0.6 now.
  A call that names another host is not linked. Addresses put together with `+` are read in `request` calls as well. Tests
  that request a route use the same rule as before, now shared. Existing graphs are rebuilt once, by the next build
  or update. The docs said that calls made with `fetch` and `axios` are linked: they are not yet, only one frontend layout
  is read, and `impact` does not follow these links. The docs now say so.
- **A call through a TypeScript type `A & B` is linked.** Its methods had no link, nor had those that an interface inherits
  from its second base. In Yarn's own repository, 2,454 of the 3,944 calls from other packages into its file system
  package that had no certain link have one now. Where several parts of the type declare the method, each gets a possible
  link. Existing graphs are rebuilt once.
- **The links of React components and hooks have their lines.** Where only one component or hook in the project had a name,
  the link from the component that uses it had no line and no tier, and `trace` could not say where it is used. With
  `--frontend`, an update could also store such a link differently from a full build when another file got a component of
  the same name. A
  component that renders itself has no link to itself any more, as with functions. Existing graphs are rebuilt once.
- The first line of `code-intel review --backend codex` named code-intel beside the model, also where the model reviewed
  without code-intel's facts. It names code-intel now only where its graph took part.
- `code-intel build` follows `export *` in TypeScript and JavaScript in one step for each module and name. In a project
  whose barrels export each other, the time doubled with every level. A name is now also followed through any number of
  modules, and one that two `export *` give differently has no link at any depth.
- `code-intel sites` no longer takes the `f` that opens an f-string for a use of a symbol named `f` (Python 3.12+).
- `code-intel build --incremental` with other languages than the last build (`--no-language`, `[languages]`) builds
  everything again. An update parses changed files only, so the unchanged files of a language that was switched back on
  stayed out of the graph, and those of one that was switched off stayed in it. A graph built before this version is built
  anew once.
- For contributors: on a busy Mac, a test that builds one small file no longer waits for minutes at background priority.
- For contributors: a test that forgets the scratch folder of a review fails by its own name. Before, another test failed
  in its place, and only when both ran in one worker.
- The docs say what an incremental build does: it reads the files that depend on a changed one too, and runs the
  whole-graph stages after every change of a source file.
- **`diff-impact` reads every file that names something removed.** It parsed the first 200 files that have the name as a word,
  in a comment too, and called each use in the rest unclear from its text. A removed method with a common name (`of`, `get`)
  was so said to be used at calls of other classes, also where the class stands right beside the call. The limit is gone; a
  file where the name of a method stands in prose alone is not parsed.
- **`impact` over MCP says how to get what it cuts.** It named ten test files at most, no test by its line, and never more
  than 200 symbols. `include=["all"]` now lists every symbol and every test with file and line, and each cut list names
  that call. Code that uses a symbol without calling it is no longer named a caller, and a helper, or a file that only
  imports the symbol, is no longer counted as a test.
  - A pytest fixture whose name starts with `test` is no longer counted as a test, in `tests-for` either, also when `fixture`
    is imported under another name.
- **TypeScript and JavaScript imports through an alias or a workspace are linked.** In a project that imports by `@/lib/pay`,
  as `create-next-app` sets it up, or by any other alias, by `baseUrl`, or from a package of an npm or yarn workspace, the
  import and the calls through it had no link. `callers` and `impact` left those uses out without a word. An import now
  leads where `tsconfig.json`, `jsconfig.json` and `package.json` say, in the order TypeScript uses. Existing graphs are
  rebuilt once.
- **`impact`, `callers` and `where` could miss the symbol you meant when more than 50 share its name.** They read the first 50
  matches that the database returned and chose among those. So a test could be offered while the function itself was not in the
  list, and a name could be taken as clear although a second function has it. Now all matches are ranked, and the counts are
  true: `where` said `50+`. The same goes for `where` with a part of a name, which stopped at 100, and for the server when a graph
  has no search index. In `where --json` the key `capped` is gone, as nothing is cut before `total` is counted.
- **Packages of a repository with several projects are found.** `from shop.tax import tool` had no link when `shop`
  stands in `packages/shop/src` or in a folder that the settings of the build tool or of pytest give to import from. A
  package in any other folder, `lib/` included, is linked as possible. Existing graphs are rebuilt once.
  - A package that lies in several projects without an `__init__.py` (a namespace, as `opentelemetry` in OpenTelemetry's
    18 projects) is one package, as in Python: imports between the projects have their links.
  - A file deep in such a package no longer takes the folder above it for a place to import from: `grpc` beside
    `.../otlp/proto/grpc/` is the library.
- **An update of a graph built with `--frontend` keeps its folders right.** A TypeScript or JavaScript file in a new folder
  came without that folder and the links from it, until the next full build. The folder is added now, and it goes when its
  last file goes.
- An update keeps the link between an API call in the TypeScript and its route. When only the route's file changed, the
  link was lost, stayed away when the route came back, and the call was still marked as matched.
- **A Python function that imports a function of its own name is linked to it.** A public wrapper (`def pager(): from .impl
  import pager; return pager()`) had no link to what it wraps: the call was taken for recursion. So a change of the inner
  function had no caller, and everything that uses the public one was missing. Existing graphs are rebuilt once.
- Rust builds could stall when several glob imports led to the same modules. Name lookup now visits each
  module once per question and respects private imports when following re-exports.
- **The same code could give two different answers.** Where two results are equally good, the one that the database
  returned first was taken. That order differs between a full build and an update of the same code, and `impact` could even
  differ between two runs on one graph. A fixed rule decides now.
  - `code-intel impact` and `code-intel callers` name the plainest reason for a dependent: a call before a type use. Where a
    symbol uses several methods of a class equally surely, `callers` always names the same one.
  - The three callers and callees that the hook adds to a search are the same ones each time.
  - `diff_impact` with `include=["all"]` or `["summary"]` lists the surest and nearest symbols first, as `impact` does.
  - The lists of communities, processes, coupled files, changed symbols and endpoints, the kinds in `overview` and the
    dead code in the explorer keep one order.
- `code-intel review` in a shallow clone gave a line to the commit that only formatted it when the commit that wrote it
  is not in the clone. Such a line now has no known author. A clone exactly as deep as the history is no longer taken
  for a cut one: a fix in the very first commit is found there too, and no note says that history is missing.
- **A TypeScript or JavaScript call leads to the function that runs.** Existing graphs are rebuilt once.
  - A call belongs to the function it stands in. A call in a helper inside `plain` was a call of `plain`; it is now
    `plain` to `plain.helper` to the target. Class fields that hold a function and the methods an interface declares are
    symbols too.
  - A call has a certain link only when its value can have one type. The types of callbacks' parameters, casts, object
    types written in place and second names of a function are followed, so more calls have a link. Where only the compiler
    can choose, as between overloads, the links are possible ones (0.5) and none is certain.
  - After `const api = make()`, `api.save()` was a call of `make`. It is a call of `make.save` now, and `make` has the
    callers that call it. `api` links to `make`, and who reads `api` to `api` (`REFERENCES`), so what a change of `make`
    reaches can still be followed.
  - An import is an import, not a call. A file that only imports a function was listed among its callers. Re-exports,
    `import()` and `require` link files.
  - Every tracked file is read, whatever its folder is called. A committed file in a folder such as `build`, `dist` or
    `__mocks__` was skipped. Minified files, declaration files and `node_modules` stay out.
  - `await load<User>(id)` has its link, and what it returns has its type.
  - An incremental build gives a TypeScript file the links a full build gives it. With `--frontend`, a changed file makes
    the update read every TypeScript file again, which costs time in a large repository.
- `code-intel review --units --no-graph-context` left out a new or deleted Python file that holds only functions and
  classes, as if it held only comments: for the side that it does not have, git was asked for an empty path and answered
  with a list of files.
- **`tests-for` and `trace` search to the end.** Where one step of the search reached more than 20,000 symbols,
  `tests-for` left the rest out without a word; `trace` did at 5,000 and said so. Neither cuts any more. Among very many
  paths `trace` could say that there is none; the best one is now always found. Only the list of further paths still
  stops, after 50,000 partial ones, and says so.
- `code-intel review` of a range of commits stopped with exit 2 when the commits are signed and git is set to show it
  (`log.showSignature`): git prints the check of the signature into what code-intel reads. Every git that a command or
  the MCP server starts now runs with that setting off; your own setting stays as it is.
- Two forms of valid TypeScript that the grammar rejects keep the symbols and calls around them: a generic call signature on
  a line of its own after a member without a semicolon, and `export type * from`. Other gaps of the grammar are as before.
  Existing graphs are rebuilt once.
- The `cypher` tool answered "No active transaction for ROLLBACK" to some failed queries, such as one with a misspelled
  property. It now shows what the database says about the query.
- **`diff-impact` and the pull request report follow every changed symbol.** The MCP tool and the explorer looked for the
  dependents of the 25 most called ones, the report for those of 150, and of the tests to run likewise. What depends on a
  changed symbol is now read once for the whole diff, so all of them are followed. The full answer over MCP names each
  affected symbol once, with counts for each changed one, instead of the same rows again under every change.
- **An update knows the module again when the package of its name goes.** After `shop/cart/__init__.py` was added beside
  `shop/cart.py` and removed again, `build --incremental` had no link to what `cart.py` defines, and a change of `cart.py`
  while both stood took the calls from the package. A full build was right. Existing graphs are rebuilt once.
- **A command could name a wrong symbol, or leave one out, although the graph held the right one.** Kuzu 0.11.3, the
  database, reads rows in batches. When a batch has one row, a condition such as "the id is in this list" can take the
  place of a row from an earlier batch, so one row of the answer is another symbol and the right one is missing. In a lab
  test, GitHub CLI's graph was loaded 100 times and the same 89 questions were asked each time: 47 of the loads gave a
  wrong caller. In one case `code-intel impact` rated a function 0.640 instead of 0.512. Most commands ask such questions,
  among them `impact`, `diff-impact`, `callers`, `trace`, `tests-for`, `where`, `overview`, `dead`, `changes`, `why` and the
  review, and so does the page of `code-intel explore`. The graph was right, so it does not have to be built again.
  - **An update could also delete a wrong symbol from the database, or keep one that is gone.** This is rare: the
    last batch must hold one row (2,049 rows, deleted ones included, or 2,048 more for each further batch), and the
    update must replace that row. Among 84 commits of three Python projects no update met it. With the size set to that case, 9 of 18 updates did:
    7 noticed it and built in full, two kept a community that no longer exists. A full `code-intel build` removes such a
    leftover.

  All of code-intel's own queries now go to the database in a form that it answers correctly. So do conditions such as
  `n.id IN [...]` in queries that you write yourself (`cypher` tool, `code-intel explore`), unless the same `WHERE` also has
  a `CASE` or a path with `->`. There, and with other conditions that Kuzu tests wrongly, such as `list_contains(...)` or
  `CASE WHEN n.is_test`, a row can still be wrong.
- A pull request based on another open pull request can now add its own changelog entry without counting the earlier one twice.
- A review prints only what is meant for you. Each one printed two lines, "Files that git does not hold in ... are not
  known", about the folders in which it reads the two commits. Its findings were not touched. A build with `--frontend` no
  longer reports two feature-flag files as missing in a project that has none.
- A build no longer says that a right graph "may be too shallow for impact analysis", nor prints how deep calls go from
  entry points. Both looked at web routes only, so a project without routes read four zeros.

- `code-intel review` in a shallow clone, as many CI jobs make one, could report that a change undoes a recent fix when
  it does not. git names the commit where the clone's history starts for every older line, and when that commit was a
  fix, the review took it for the author. A review now takes no line for the work of such a commit, in the
  findings, the history facts and the history section that a model reads. That includes the lines the commit did write:
  the clone cannot tell them apart. The review says once how many removed lines it could not check for that reason.
  `git fetch --unshallow` brings the missing commits.
- `code-intel build` and `code-intel review` stopped with `StopIteration` on Python code with a method whose only
  parameter is a typed `*args` or `**kwargs`, such as `def join(*parts: str)` in a class.
- `code-intel build` stopped with a Python traceback in a project without a first commit, even after the
  `git init && git add -A` that its own message asks for. It now builds, and `--incremental` updates the graph before
  and after the first commit. Where nothing is added yet, it says that git tracks no file there, also for a
  `--frontend` and for an entry of `[[repos]]`. Commands that compare with a commit, such as `review`, `changes` and
  `diff-impact`, say that there is none.
- `code-intel docs` stopped with `IndexError` when a folder with its own page was added to git but not committed yet.
- An incremental update, for example after removing a file, could make `code-intel dead` fail or give a symbol
  another symbol's metadata. The next build, including `build --incremental`, rebuilds the database automatically.
  To keep values intact, `graph.db` now uses more space. In three local Mac builds per project, its size rose from
  6.36 to 10.91 MiB for HTTPX, 10.33 to 21.38 MiB for TanStack Query and 19.02 to 47.61 MiB for GitHub CLI.

- **A name is followed through a package under `src/`.** When `src/shop/__init__.py` says `from shop.tax import tool`,
  `from shop import tool` in a test had no link to `tool`. The same holds for `lib/`, for a package deeper in the
  repository and for what a script takes from another. A chain of more than five modules is followed to its end. Existing
  graphs are rebuilt once.
- **An import finds the file beside a script.** `from helper import tool` in `scripts/run.py` is `scripts/helper.py`, as
  Python looks in the script's own folder; it had no link, or one to another `helper.py` at the top. The same holds for
  the folder around the outermost package a file is in. Existing graphs are rebuilt once.
- **A function named by its path in a string is linked, as possible.** `monkeypatch.setattr("shop.cart.total", ...)` had no
  link to `total`, so `tests-for total` left that test out. Existing graphs are rebuilt once.
- **Calls through a star re-export are linked.** With `from ._client import *` in a package's `__init__.py`,
  `import httpx; httpx.Client()` linked nothing, and neither did any call on that client, so `impact` and `tests-for`
  named almost no test of such a package. The name is now followed to the module that defines it, through chains of star
  imports, and `__all__` decides what a star import brings. Of `try: from .fast import *` and
  `except ImportError: from .slow import *`, each is a possible link, as it is for named imports. What gains is code that
  uses such a package from outside, its tests above all: in httpx 0.29.0 all but 19 of the 1,454 new pairs of caller and
  callee start in a test. A project without such imports keeps the links it had. Existing graphs are rebuilt once.
- **A name that a package lists in `__all__` may still be one of several.** When such a name comes from a star import
  further down that stands in `try` / `except ImportError`, `from pkg import cost` had one certain link, to the fallback.
  Each is a possible link now. Existing graphs are rebuilt once.
- **`tests-for --diff` leaves no changed symbol out, and lists the nearest tests first.** Of a diff with more than 60
  changed symbols it looked at the first 60 by file. And a test file named after any of them came before a test that calls
  the changed code directly.
- **A name that imports in different branches bind is linked to each of them, as possible.** After
  `try: from fast import run` / `except ImportError: from slow import run`, a call of `run` had one certain link, to
  `slow.run`, though Python takes `fast.run` when that module is there. It now has a link to both, at 0.6. The same holds
  for `if` / `else`, for a base class or an annotation, and for a file that takes the name from such a module (decision
  0149).
- **In a repository with a C or C++ file, an incremental build stores the same metadata as a full one.** The C step gave
  every node without metadata an empty one, in full builds only.
- **A class extends the parent Python gives it when a file defines that name more than once.** `class Child(Parent)` in
  one test method was linked to another test's `Parent`, `item: Item` in a method of a class with its own `Item` typed
  the object by another `Item`, and an incremental build picked a different wrong one from a
  full build. Bare class names now resolve by Python's scoping rules (decision 0149). Existing graphs are rebuilt once.
- **A method that calls what only its subclasses define has callees, and they have it as a caller.** `Storage.save`
  calls `self._save`, which only its subclasses define, so the graph had no edge to `FileSystemStorage._save`, and an
  impact walk from it found no caller. The call now reaches each subclass's method, and `self.form_class()` reaches the
  class that the attribute holds, both as `override_dispatch` (0.6). Existing graphs are rebuilt once.

- `diff-impact`, the pull-request comment, the MCP tool `diff_impact` and the explorer's changes overlay no longer say
  that unchanged code will break. A deletion was pinned to the line before it, so the function above a deleted one
  counted as changed, and so did its class; a docstring or comment counted as code; and the MCP tool and the overlay
  took every symbol of a changed file as changed. All four now read the diff from both sides through one function. On
  click #3929, which deletes unused code, "will break" goes from 289 symbols to 0 in the report and from 1,169 to 1 in the
  MCP tool. Code that still uses what a diff removes is now listed on all four, as "will break" where that is proven and
  as "unclear" where the code does not settle it. They also say what they do not follow: a file that does not parse, code
  changed at module level. `changes` and `tests-for --diff` had the same deletion error and are fixed too. See decision
  0151.
- **"Will break" is said of direct uses only.** `impact`, `diff-impact`, the pull-request comment, the MCP tools and the
  explorer gave it to a caller of a caller too, when every call on the way was certain. Those rows are now "likely
  affected"; none is dropped. Code that builds an object counts as a direct use of its `__init__`. See decision 0152.
- `impact`, `callers`, `tests-for` and `diff-impact` list code that passes a function on without calling it
  (`items.map(parse)`), a React component that renders the changed one or uses the changed hook, and for an interface or
  an enum the users of its methods, as they do for a class.
- `diff-impact` names a changed React component, hook, interface, enum and type alias. It knew functions, methods and
  classes only, and said nothing of a change to the others.
- The command line finds a React component, a hook, an interface, a trait, an enum and a type alias by its name. `impact`,
  `callers` and `where` said that no symbol had the name.
- `code-intel callers` lists who calls a symbol, and in a group of their own those that only refer to it: pass it on,
  extend it, import it or name it as a type. Only the first are in the count, in the text and in the JSON (`references`).
- `impact` of an interface no longer says that code which only calls one of its methods will break. That code never names
  the interface and breaks when the method changes, so it is one tier lower.
- A Python file that CPython parses is no longer dropped from the graph because of a grammar gap. The tree-sitter
  grammar lags the language: it rejects `return 1, *[x for x in y]`, for example. Its error recovery then swallowed
  the statements after the error, and the build kept only error-free trees, so the whole file left the graph: its
  symbols, its callers and its tests. Now the build edits the source until the grammar reads it, one statement at a
  time, least edit first, keeping every line and column. Each edit is listed in the File node's
  `metadata.parse_gaps`. A file CPython rejects too stays out, and `code-intel review` quotes CPython's error.
- Every option of every command now says what it does in `--help` and on the CLI reference page. Four did not:
  `companions --repo` and `--limit`, `review --format` and `--verbose`. A test fails on any new option without a
  help text (`pytest code_intel/tests/test_cli_touches.py`).
- The generated-docs grader (`eval/docs_facts.py`) counts a folder's files in the languages a build of the checkout
  parses. It counted a JavaScript file in a Python folder, which a plain build does not index, so the docs check
  failed on a page whose file count was right.
- `code-intel docs` no longer rewrites `docs.json` when no page changed. Its `commit` used to move on every run,
  so a CI job that commits on a diff would have committed on every merge.
- Generated module pages make no call-based claims about symbols whose language is not call-traced yet
  (`calls_traced: false`, for example Java at L2): no test reach, call map or dead code, and a note saying why.
- A module page's history counts only the commits that change documented code. In a repository with more than
  5,000 commits, any commit (a README edit, or the commit of the regenerated pages) used to push the oldest commit
  out of the window, change the owners and rows of the pages that cited it, and fail `code-intel docs --check`.

### Changed
- C graph builds and updates spend less time finding which functions a macro uses.
- The TypeScript test that checks whether builds release syntax trees now runs safely after asyncio tests on Python 3.12.3 and detects trees retained in untracked cache dictionaries.
- A regression test now checks that editing a route in one of two identical Express files leaves the other file’s handler unchanged.
- C++ graph builds and updates now scan each file once for namespace boundaries.
- Servers answering questions about the same edit share one graph update. Each waiting server checks the files again before answering.
- Incremental builds reuse Java syntax and resolve imports and calls against the updated project.
- Updating an unrelated package in `Cargo.lock` can now leave Rust calls in place. The update checks which versions,
  sources and dependencies the Rust reader used, including lookups that found nothing.
- Rust updates can reuse the graph after a Cargo edit that leaves crate discovery and dependency lookup unchanged.
  If Rust files also changed, the update processes those edits as usual.
- Large pull request reviews use less memory while the reviewer reads the changes.
- Incremental builds reuse saved definitions from unchanged Kotlin files.
- Builds release TypeScript route trees earlier and finish each repository before starting the next in a workspace.
- The GitHub Action now starts a pull request report from the saved graph of the commit where the branch split from its target, when the cache key matches the installed graph format and build settings.
- `code-intel build` holds less memory while it traces the calls of TypeScript and JavaScript: of what the walk of a
  file wrote down on its way, only the places of its calls and what they tell their callbacks are kept for the end.
- When finding routes, `code-intel build` reuses the original syntax trees of TypeScript and JavaScript files it has already parsed.
- TypeScript and JavaScript builds find definitions, public statements, fields and call sites in one search of each syntax tree.
- **Updating the graph skips unchanged route scans for Express, Fastify, Hono and Koa.** A change to a shared prefix, import or middleware lookup refreshes the routes that depend on it.
- TypeScript and JavaScript updates reuse constructor lookups when the class and the files it depends on are unchanged.
- Express, Fastify, Hono and Koa route discovery shares one syntax search and reuses decoded calls within each file scan.
- `code-intel build` no longer looks through all functions of a block again each time it asks what one of them gives
  back. A TypeScript or JavaScript file with very many functions in one block takes less work where the code uses what
  they give back, in a variable or by a call on it.
- Go builds can reuse standard library declarations parsed by earlier builds on the same machine.
- `code-intel build` skips redundant lookups when tracing calls in JavaScript and TypeScript files that use `require`.
- **Reviews do less work when checking TypeScript and JavaScript changes for broken callers.** The comparison still reads both
  versions of each changed file. It skips two file summaries that only other checks need.
- The ten parts of the tests on our own pull requests are divided by how long each test file takes now, and a script makes
  that list again from named runs at GitHub.
- Tests check that six independent builds of the same project produce the same graph, including calls and their metadata.
- The review and `diff-impact` answer sooner when a pull request changes many fields of one type.
- **`code-intel pr` and `code-intel prepush` can reuse the report's graph for review.** When the graph matches the commit or open edits
  under review, the checks can use it without applying the change again. For edits that wait for a build, such as Rust changes, the checks
  can reuse the graph once the build includes them.
- **Rust graph updates reuse declarations and calls from unaffected files.** An edit follows the calls that could depend on what changed, including calls whose target was previously missing. The first build takes longer because it saves the declarations and lookups that later edits can reuse.
- `code-intel build --incremental` reuses NestJS app settings when an edit inside a controller method leaves their inputs unchanged.
- Owner pull requests start their ten test parts from the timing snapshot in the checkout. The final check verifies every assigned file, including reports kept from earlier attempts.
- Review and update tests reuse the same starting project across cases. Each test edits its own copy. Repeated checks that caught the same mistakes have been removed.
- Builds and updates do less work when checking for unused code, especially in projects with large settings files
  or file patterns that cover many folders.
- After an edit to a NestJS service, incremental builds can reuse the routes and framework entry points of unchanged files.
  Existing graphs rebuild once to record the new information.
- `code-intel pr` and `code-intel prepush` release the graph used to select tests
  before loading the graphs for review.
- **Reviews reuse line numbers when checking references to removed names.** If several references appear in the same edited or renamed file,
  the review now remembers where each unchanged line came from as it reads through the file.
- The code that follows Python calls is split into smaller files by what each part does. Answers and graphs stay the same.
- **Reviews spend less time checking removed names in TypeScript and JavaScript.** When a file still uses a name or imports it under an alias,
  the review checks whether a local declaration gives it another meaning. It now checks only the names it needs and remembers each answer
  while looking through the file.
- **Graph builds and updates skip unused work.** The explorer now finds callers and process names in the graph when asked.
  New revisions no longer store or inherit `hot_graph.json`. Older graphs remain readable.
- **`impact` answers sooner about a symbol with many users.** It looks for each name only in the files that have it, and no longer reads pages of
  docs, of which it tells nothing. The answers stay the same but for one case: a second name that only a page of docs gives, `import X as Y`, is not
  looked for in the code any more. `callers` and `sites` still count the lines in docs.
- **The graph of a large TypeScript project needs less memory.** While calls were linked, what had been found out inside each file stayed until the last file was through, and every parsed file stayed until long after that. Now a file lets go of it
  when it is through, and the files go when the calls are linked, in a build and in an update. The graph is the same.
- Owner pull requests split the test suite across ten runners while release candidates keep five parts per Python.
- **`explain` answers sooner in projects with large files.** It reads all the functions that it needs of a file together. What it says stays the same.
- Release candidates run the Docs, fresh install and graph checks before publication, while pull requests keep the changelog and test checks.
- Review comments on removed lines (`description-why`, `undoes-recent-fix`) name the commit that the lines came with and
  its subject. They no longer quote a sentence or an issue number from the rest of its message, nor say that the
  description leaves its reason out: nothing in a message says which lines a sentence is about.
- The tests for review answers, saved reviews and reader cleanup can now run on separate CI workers.
- Docs CI reuses the graph that generated the code map when checking its facts.
- Agent reviews focus on code and settings when a change also includes tests, documentation, lockfiles or generated files.
  The review names the files it skipped by kind. Tests and docs no longer count for the limit of 2,000 changed lines, so more of the code of a large change is read.
  Markdown prompts and instructions with Agent Skills front matter or nearby program code stay in scope.
- **When a change gives a type a new field, a review by Codex can hear sooner in a large project what the change touches.** The types that others name
  are looked up once, and no longer for every type again.
- Graph-backed reviews return their answer without waiting for Python to tear down the graph.
- **The agent's review of a large project asks its first question sooner.** While the two kept code graphs were loaded and indexed, Python's garbage
  collector went through them again and again, though nothing of them could go before the review ended. It rests meanwhile now.
- Reviews can finish while their temporary snapshot files are being removed.
- **In a large project a review by Codex that you read in the terminal asks the model sooner.** Before, it first worked out which code of the whole
  project is not used, and only `--format json` and `--out` say that. Now it does so for these alone. A graph that is kept without it is finished
  when somebody asks for more, and need not be built again.
- Reviews select tests faster when many changed symbols reach the same code.
- Builds and updates reuse route matches for repeated requests and compare shared route text once, so projects with many API routes spend less time linking client calls to server handlers.
- **The code of the review by Codex in two steps is gone.** A review by Codex with the code graph is one agent that searches it, and `code-intel review` did not start the two steps any more. Two sentences read differently: a review that ended because it had
  used up what it may cost said "were used up", and says "was used up" now; and where the code graph could not be built, the note says why, also in a review of more than two minutes, where it could say that the graph was not ready in time. `python -m code_intel.review.flows`, which made the review in two steps, names the program that makes it now.
- **`code-intel review` with Codex lists what it left out because the author says that it is wanted.** Where the description, a comment, a docstring or the docs of the change call a fault of medium or low grade wanted, it was no
  issue, and the review did not say which one it had left out. Only `--fail-on` named it, and only where nothing else shut the gate. Now it stands under LEFT OUT, as in the other reviews, with its grade, its place and the words of the
  author, and here also with the place of these words. The first line says how many there are, and the JSON has them in `accepted`. What a gate counts does not change.
- **`code-intel review` with Codex is one agent that searches your project through the code graph.** The graph has your change built in already. The agent gets what you write about the change and the diff, of a small change with the
  code around it, and looks up whatever it needs, inside of the pull request and outside of it: what the change alters and who uses that, also by an interface or by an old name, the code of any name, any lines of any file, and a text
  anywhere in the project. It hands in each issue as soon as it has proven it, so what it found stands also when the review is ended early. Such a review says why, calls itself `incomplete` and ends with exit 2. The agent begins when
  the graph is ready. A large change is read in parts by two or three agents side by side, so it can cost three times as much as a small one, usually up to about 1.20 dollars with gpt-6.2-sol at the standard speed. What you say is
  wanted, in the description or in a comment, a docstring or the docs that the change adds, is not among the issues, but for one graded high or not at all, and one that the agent takes for a security hole, a secret that gets out or
  lost data. `--fail-on` still counts what is left out so, unless the words stand in a text that you give with `--description`. Without a graph the review is as it was.
- **A bug that was there before your change is now one of the issues of `code-intel review` with Codex.** It stood under the bugs already there, behind all others, also where it was the worst that the review had found. Now it
  stands where its severity puts it and says "It was so before this change." It still shuts no gate: `--fail-on`, and the last line of the markdown for CI, count only what is new. And what is wrong on a line that your change writes is new, whatever the
  model says of it. It called such a bug older where the new line takes over a fault of the code before.
- **`code-intel build --incremental` leaves a group alone when one of its members comes or goes.** The id of a group was made of all its members, and
  the text that `query` searches for each of them held the name of the group. So one function more wrote the links and the texts of the whole group
  again. Now the first member gives the id, no text names the group, and a text is made again when something that it reads has changed: the symbol,
  its file, its calls. In 24 commits of four open projects updates made 1,970 texts again in place of 45,777, and the graph and each text were those
  of a whole build. A group is still found by its name. The first update after this version is a whole build, and local vectors are made once anew.
- **For contributors: the type check knows that a TypeScript function may be unknown.** The lists of functions in
  `pipeline/languages/ts_calls.py` say in their type that a function may be None, so code that reads one without asking for None is an error.
  Where it is handed on as `Any`, the check does not see it. A build ended at a place that did not ask.
- **`code-intel build --incremental` needs less processor time after a small change, and other commands end sooner.** In four open projects
  (rich, hono, cli/cli, tokio; one ordinary commit each) such an update took 3 to 11 % less, with the same graph. When the graph was stored, Python
  went through everything in memory once more, for objects that hold each other, and again when the program ended. A process that ends with
  the command does without that. One that goes on, as a server does, still makes that search and gets its memory back. In rich,
  `dead` went from 0.41 to 0.36 seconds of processor time, and what a second review of the same commit does before it asks the model from
  0.91 to 0.69; `impact` stayed as it was.
- **`code-intel review` with Codex looks for what your change breaks elsewhere.** It read the change and opened files by itself, without the
  code graph. Now it looks around by itself, through the graph: the note on the one agent that searches
  your project says how. It waits up to 120 seconds for the graph. Where that takes longer, the model reviews the change without it, and a line says that
  the code around the change was not checked. Both sides of the change are built as graphs and kept in `.code-intel`; `--quick` builds none.
  What was wrong before your change stands among the issues and says so. What you did on purpose is left out where the pull request says so itself, in its text, a comment or
  the docs, but no issue of the grade high, no security hole, no secret that gets out and no lost data; with `--fail-on` it still counts. At most 2,000
  changed lines are read (`[review] most_lines` in `.code-intel.toml`), and what was not read is named. `gpt-6.2-sol` is asked, or `gpt-6.3-astra`
  where codex does not list that model for your account. When your change writes again what the project has already, `review` suggests sharing it: that is
  no issue, and no gate counts it. And `review` and `pr` call it an error again when a class loses a method and the object is surely of that class
  (`Cart().pay()`), though a class below it still has the method. And an answer of the model that lacks a closing
  bracket, or is cut off, gives its finished points: it ended the review with an error.
- Review reuses the Python syntax tree and Git history for changed functions in one file. History checks cover every requested range, including when a change removes more than 20 separate ranges.
- **The explorer's tests need less than half of the processor for Chrome, and leave no copy of it on a Mac.** They started Chrome with two settings
  for the 3D map that is gone, and ended it from outside, after which Chrome leaves a copy of its whole app behind. Nothing changes in how
  code-intel behaves.
- **`impact` works less where its answer reaches many routes or events.** Such a function has no name, so the lines that ask for it are looked for by its
  text, `/orders`. The word to look for was worked out again at each place in the project that has it; now once for each text. The answers are the same.
- For contributors: a pull request may write in the short version of `CHANGELOG.md`, the part above "Unreleased", beside
  its own entry. The check refused every edit of that file. The full list below is still written by the release script
  alone.
- **Each case of the tests for an update has a repository of its own.** In the one that they shared, a case could do the work that
  another was there to ask for, and hide what is wrong with it. Nothing changes in how code-intel behaves.
- **A test asks again that a test run which kept every trace says nothing of the trace limit.** That question got lost when the
  tests of selected tests were put together. Nothing changes in how code-intel behaves.
- The tests of `diff-impact` ask once more for a change of a docstring alone and for a removal alone: the answers with no changed code and
  with no changed symbol.
- For contributors: `docs/review.md` and record 0181 say that an update starts from the last graph kept where it writes, and that a search ranks
  by the stored vectors alone.
- For contributors: `docs/review.md` and record 0181 say exactly from which graph a build and a review start, and the test of an update whose last
  build did not record its languages comes to that check again. Since graphs are noted, it had passed without it.
- The tests of a review say what becomes of one failure that is found twice and judged twice: it is confirmed when either verdict confirms
  it, as severe as the graver one says, and what a caller reaches does not go into what none reaches.
- Four tests of a review tried every value of one list with every value of another. They try each value once now, and the pairs
  that the code treats apart: 39 cases in place of 64.
- Code that only Windows would run is gone: the build lock, a review's scratch folder and login check, the peak memory of
  `--profile`, the settings of Go, the limits of a question to the graph and the update that a Grep starts each have one way, that of
  macOS and Linux. Nothing changes there.
- **Rust: a project with a module that brings in hundreds of others is built much faster.** One file of teloxide has 204 lines like `pub use message::*;`,
  and each name was looked for behind all of them, also after it was found. The search ends now where a name is found that every build has. A build of
  teloxide takes less than 10 seconds of processor in place of more than 50. What only some builds have, by a `cfg`, is still looked for behind each line.
- **The first review of a project starts from the graph that is already built.** After `code-intel build`, a review built the whole graph of the base commit once more.
  Now it takes whichever kept graph the fewest files differ from, of a build, a question or an earlier review, on any branch and with uncommitted edits, and reads
  only those files again. The result is the graph of a whole build, link for link. Existing graphs are rebuilt once.
  Where a project commits its `.code-intel/` folder, no graph in it is used, not even that of an earlier review: a branch could bring one that hides what it breaks.
- **One table says into which units a change is cut for the review.** 29 small changes lie side by side in one repository and are
  reviewed once; five tests take the place of one or more for each change. Nothing changes in how code-intel behaves.
- **The tests of what still uses a removed name share two reports.** 81 cases that each built a repository and its report lie side
  by side in two, and one Python runs the code of all 41 that are held against Python. Nothing changes in how code-intel behaves.
- **The tests that an update equals a full build share one history.** Seventeen cases that each built a small repository several
  times lie side by side in one, and each step compares every stored column. Nothing changes in how code-intel behaves.
- **The test of how a description's named tests are looked for reviews one repository once.** 31 cases that differed only in the
  name are one table now. Nothing changes in how code-intel behaves.
- **The tests of two review rules, for recent fixes and for tests that break, look at one change with all cases in it.** Before,
  each case had a repository and a review of its own. Nothing changes in how code-intel behaves.
- **The tests of removed names and of calls that reach another definition share two reviews.** 93 cases that each made a
  repository and reviewed it lie side by side, each with names of its own. Nothing changes in how code-intel behaves.
- **Five test files build their sample project once, not once for each case.** What they check is the same. Nothing changes in how
  code-intel behaves.
- **A pull request of the repository's owner is tested on Python 3.11, the oldest that code-intel runs on, in place of 3.13.** What is too new for 3.11 is seen there, and no later than when the release runs all three.
- **The check of code-intel on its own repository does not end by chance any more.** It builds two graphs side by side, and one could start
  git in the moment in which the other set git's variables. Nothing changes in how code-intel behaves.
- **The tests of functions that move to another file share one review.** 38 cases are projects of one repository now, each
  with names of its own. Nothing changes in how code-intel behaves.
- The tests of async contracts and of swallowed exceptions judge their many small cases in one review, each in a package of
  its own: 24 tests in place of 70, with the same faults caught.
- Releases use the GitHub Tests workflow on the combined commit. The separate macOS suite runs nightly and on demand.
- The tests of a review in units, and of what a caller can pass, build each change once and look at it many times: 29 tests in
  place of 59, each case still judged.
- The tests of required fields and of a write after a read judge their many small cases in a few reviews: 19 tests in place
  of 40, each case still judged.
- **The limits in the review docs are the ones in the code.** `docs/review.md` names 28 of them, such as how many callers of a function are
  shown. A test compares each sentence with its constant, so the page cannot fall behind.
- **Beside Rust or C, a new version number, a comment or a workflow step that starts no script makes no question wait.** An edit of a
  settings file has the graph updated, about 7 seconds in a project of our own size, only where it tells the graph something new.
  Existing graphs are rebuilt once.
- For contributors: the test of what an update does to links begins with an update that reads only the calling files, and has two stories in which
  the calling file itself is edited: its own branches, and a call that it gets.
- **A file with thousands of functions no longer slows down the search for unused code.** For each line that reads a name, all functions of the file
  were gone through to find the one around it. Now its lines and functions are gone through once, together.
- **The README and the docs name every language in their first lines.** They left Rust out, and C, C++ and Kotlin stood there as "and more".
- **`impact` names every line of a direct user.** It named the first ten and then said "... (23 places)", but whoever changes the function has to edit each of them. A
  file of tests that uses the symbol outside of a named test, as in TypeScript, stood there by its name alone: it has its lines now, too. In a long answer the rows come
  first, then the lines of the program, then those of the tests, and what has no room is told with the command that has it.
- **The first answer after an edit comes a little sooner.** Such a question asked git three times for the list of all files, and looked at each
  file as often: to compare the graph with them, to look for an older graph that fits, and to update. Now it hands on what it has seen.
- Tests only: the forms that a Rust macro can have in front of an arrow (`hashmap! { helper(1) => 2 }`) are tested at the
  top of a file alone, no longer in a function as well, and the ten that were right before the cure they came with are gone.
- **`impact` answers sooner for a name that is a common word in a large data file.** For `url` and `search`, which stand 97,000 and 48,000 times in one file,
  a fifth and two fifths of the time of the processor went into three questions asked of each place at more than they cost.
- **`impact` names a line of settings, a script or a page only where it may use the symbol, and counts the others.** For a function `set` it named each
  `set -e` of the shell, and for `test` each job `test:` of a workflow, so the answer was never whole. Now a line is counted, not named, where its form
  shows another meaning: a command of its own, a key, a comment, a part of a path, of an option or of a longer word. The answer says how many there are and
  gives the command that lists them, for whoever renames or deletes the symbol: `code-intel sites --name set --beside`. Every other form is named:
  `lib:duty`, `on_pay: add_item`, `uv run invoke lint`, `gulp styles`, `<hook>add_item</hook>`. And every file that has a name is looked at: the answer
  stopped after 200 files, and could not be whole for a name that stands in more. Only a name with more than 150 open lines of code, for which no answer
  is whole, has the lines of further files counted, with the command that judges them. In a file over 2 MB each place of a name on a line counts, not the first.
- **After an edit of something that a TypeScript file exports fewer files are read again.** An update read whoever imports the file, directly or
  through others, if the file showed anything else than before. Now only those to whom a name of the edited statement leads: another prop type
  is nothing to who imports a helper from the same file.
  - Your next build builds the graph once in full.
- **"Will break" is said only where something breaks, with the reason.** You change the inside of a function, and `diff-impact`, the pull
  request report, the MCP tool and the explorer marked everybody who calls it "will break". They look at what became of the
  declaration now, and read each call as it stands after the change:
  - only the body changed, or the call fits as before: callers **use it directly** and may behave differently;
  - a name that is gone or cannot be seen any more, a call that Python, Go, TypeScript, Rust or Java refuses now (`missing required
    argument 'currency'`, `it takes 2 arguments now, and this gives 1`), a line that sets a property whose setter is gone: **will break**;
  - a base class that goes takes its members along: `cart.log()` **will break** where `class Cart(Log)` became `class Cart` (Python).
    Who else uses such a class **may not fit**, and the check does not pass that. Where a class of Python loses a method or a
    constructor of its own, the call is read against the one of its base, or the one that `@dataclass` makes, and so is a call that
    builds a class below it;
  - a type, the result, a decorator, an `async`, or a call that nobody can read (`price(*row)`): **may not fit**, with what changed;
  - a caller that the same diff edits is told when its call was forgotten, and so is a call outside every function, in a script or a
    test: the report left those out;
  - an interface asks for one method more: who implements it in TypeScript or Rust and does not have it is told, and in Go the line that
    hands over a type without it;
  - in Java a call that gives another number of arguments than the method takes keeps its link: it was gone from every answer;
  - `--fail-on will-break-outside` no longer fails for a changed body. It fails for what will break, and where the parameters are different
    and nobody can tell that a call fits (a React component, C and C++, `price(*row)`, another type), and names how many more may not fit;
  - `impact` says who uses a symbol directly, and of nobody that they break: it does not know what you will change. In `--json` these
    rows are under `uses_it`; `will_break` is still there, and empty.
- **After an edit in the body of a TypeScript function you wait about a third less for the answer in a large project.** Of a function without a
  written return type its callers learn from the body what they get, so an update took any line of it for one that they can see, and read whoever
  imports the file again, directly or through others. Now only what leads to the returned value counts. In umami one more line in `getWebsite`
  read 1,059 files again.
  - An edit inside a callback that fills or sets what the function around it returns was missed: whoever uses the result kept the links from before.
  - Your next build builds the graph once in full.
- **A model that reviews with code-intel's graph gets the code that it asks for.** With `code-intel review --graph-tools` a model that lacked a function
  to judge a place could name it, and got its first six lines. `context` now gives the whole code of a function, method, class or constant, then a
  line for each thing that it uses and for each that uses it. It takes a field, a key or a column, too (the lines where it stands), a file, a
  place such as `shop/cart.py:120-180`, a name with its file in front, or a few words where the name is not known. `callers` shows the text of
  each use, and also who renders a component, hands a function on, extends it, names it as a type, reads a field or sets it. Both take several
  names at once. `search` looks for a pattern in all files. The tools answer for 300 seconds, then the model is told to decide.
- **A commit that a test makes no longer starts git's own maintenance behind it.** The tests have one file of git settings, which switches it
  off; 19 files of the tests named an empty one, where git's defaults hold.
- **In a project with large settings or translation files the answer after an edit comes sooner.** The search for definitions that a settings file
  names by path went through every character of each one twice. Now one sign that every such path has is looked for first. In umami, with 3.3 MB
  of them, 0.21 s became 0.01.
- Review tests prepare each repeated Git history once and give every case its own copy.
- For contributors: a test session writes fewer files. It links the programs of a folder once, also when `PATH` names that
  folder more than once, and the repositories that tests make have no example hooks.
- **The first question after `code-intel build` no longer compares the project with the graph.** It compared every file with what the build had just read. In a
  Go project of 1,600 files a new server's first `impact` came after 1.3 s and now after 0.5. The build itself notes what it was made of, also
  `build --incremental` in a hook of git, after a commit, a merge or a pull. A build takes 0.05 to 0.2 s longer for it. An edit is in the very next answer,
  as before.
- For contributors: tests hold what `code-intel review` says of a Go name that several packages have: two packages of one name, an import
  that leads to another package now, and a function that is gone while others of its name stay. Nothing changes in how code-intel behaves.
- **The tests of our own measuring programs for Go, Rust and TypeScript stand in files of their own**, apart from the tests of what
  code-intel does. Nothing changes in how code-intel behaves.
- For contributors: the 470 cases of `test_go_uses.py` are reviewed from two folders in place of two commits, in about a quarter of the time.
  Nothing changes in how code-intel behaves.
- **A review reads a file once for a removed name, however many lines have it.** Since programs without a file ending are in the graph, it
  went through the whole file again for each line that it asked about. The answers are the same.
- **An edit of something that a Python file lists in `__all__` is quicker to be in the answers.** An update took such an edit for one of every name
  in the list, so a package with a long list had all its users read again. In pytest one more class in `__all__` read 143 other files again.
  - Your next build builds the graph once in full.
- **Your agent asks `impact` once.** The rules and the procedures told it to look up each name of the answer again, with `sites` or `callers`.
  `impact` has followed these names, and it says what is left to read: lines that no link explains, settings and scripts, and places that hand
  a function on as a value. The procedure says what to do with each. Where the answer is not whole only because a file outside the graph has the
  name, though in no line that can use it, it says so and names the file.
- **A function in React's `useCallback` is a symbol, as the same function without it.** `const save = useCallback(() => …, [])` and
  `return { get: useCallback(async (url) => …, []) }` had none, so nobody could see who calls `save`, and a page that takes `get` out of a hook had
  no link to it. Your next build builds the graph once in full.
- **The second question to a running server is faster than the first.** `callers`, `impact` and `sites` did the same work for each question: they read the
  graph's list of files and words, and took the stamp of every file a second time. A server now keeps what it read from a graph until the next one is
  there, and takes each file's stamp once for a question. `impact` no longer opens a file where the graph has a link for each place of the name. An edit,
  a new file or another branch is in the very next answer, as before.
- **`impact` names the lines that ask for a route by its path, and for an event by its text.** `app.get("/orders/:id", (req, res) => …)` has no name
  that another line could say. The lines with `/orders/` in a request that is put together, on a page, in YAML or in the settings of a proxy are told
  now, and those with `emit("done")` for `socket.on("done", …)`. Anybody outside of the project can ask, too: the answer says that it is whole of
  the functions with a name, and no longer of an event. `impact --json` has the lines as `asked_by_text`, and `whole` can be true there beside
  them: it speaks of the functions with a name.
- **`graph.db` has no table `Facts` any more.** It was always empty. Your next build builds the graph once in full.
- **After an edit in a Python file you wait about half as long.** The files that use the edited one are read again only if they can see what
  changed. Before, every one of them was. One function more in pytest's `pathlib.py` read 23 other files again, and now none.
  - A whole build takes 3 to 4 % longer: each file keeps a digest of what it shows to others.
  - Your next build builds the graph once in full.
- **An edit in a Python project with routes or many tests is answered sooner.** After every edit code-intel read each Python file again to find
  its routes and the tests that request them. What a file says of that is kept with it now, and only the changed file is read again.
  - Your next build builds the graph once in full.
- **An answer about a Python field, or a variable of a module, knows where in the line the name stands.** In `return total(self.total)` nothing told the field from the
  function of that name: the link had the line alone. Each place has the column of the name now, also in `Order(total=4)`; a value that gets in by its position,
  `Order(4)`, has its line. Existing graphs are rebuilt once.
- **A Go project with its `vendor` folder in git is reviewed and updated without building everything again.** Every review of one built all its Go anew, half a minute
  for a project of 1,600 Go files, since the folder was noted by the place where that one review had unpacked it. And a dependency that you upgrade now makes only
  those files be followed again that can reach the packages which changed; the other languages of the project are left alone.
- **You edit Go, and the next answer has it.** A question on the command line, in the explorer or from an agent now waits for the update after a Go edit, as it
  does for Python, TypeScript and JavaScript. Before, it answered from the last build and named the file that had changed. The update takes
  about as long as in these languages: under a second for gin, two for caddy, three to five for GitHub's CLI (18,700 symbols).
- **A line more in `go.mod` no longer builds all of Go anew.** After `go get`, an update of GitHub's CLI took 14 seconds, whatever the line said. Now Go
  asks its settings again and takes over all that has the same answers: for a module that no file imports, no Go file is read. Another name of the module,
  another version of one that is imported, another Go release or a `vendor` folder still bring what they change.
- **A build of a Go project reads only what it asks for of other modules.** One question about a package of another module had all that it
  declares read: 43,140 names in a build of GitHub's CLI, of which it asks for at most 1,991. Now the names are looked up, and a declaration
  is read when a call, a type or an alias leads to it. The graph is the same.
- **Builds, updates and reviews of a large project take less time.** What asks the graph for all links of one kind went through every link
  each time, 47 times for dead code alone. They are sorted by kind once now.
- **Dead code in a large Python project takes less time.** Whether a function is a fixture of pytest was looked up in a list of all fixtures of
  the project, also for one without a decorator, which can be none.
- **Dead code in a Python project with large files takes less time.** Six patterns for commands of Typer, Fire, Click and argparse went
  through each file that has the letters "fire" in it, also in "firefox". They go only through files that hold their own words now.
- **After an edit of a Go file, only its own package is read again.** An update read what every Go file of the project declares, and hundreds of
  files of the modules that it uses, though nothing in them had changed. What reading a package gives is kept now under a key of all that
  it depends on, as in the build cache of the `go` command, and taken over as long as the key is the same.
  - Where the modules of a project are not on the machine, code-intel learns the names of their packages from the files that use them. Each
    file was parsed up to three times for that; now once, and in an update only the files that changed.
- **After an edit of a Go file, only the calls that it can change are followed again.** `code-intel build --incremental` and a review
  followed the calls of every Go file after each edit. Now they read again what all Go files declare, compare that with the last build,
  and follow calls only in the edited files and in those that use a name which means something else now. All other links are taken
  over. The graph is the one that a full build makes.
  - After a change of `go.mod` or `go.work`, all Go files are done again, as before.
- **After an upgrade your agent goes by the rules of the new code-intel; `code-intel setup` need not run again.** The rules and the procedures were copied
  into `CLAUDE.md`, `AGENTS.md` and the skill files on the day of `setup`, and stayed as they were. Now the server says them itself, and that they hold over
  such a copy. The files keep a few lines that point there; `code-intel rules` and `code-intel skill NAME` print the texts of the installed version. A build
  or setup that you run brings older files to this form and names each one. Where these files are in git, upgrade together: an older code-intel lacks the
  two commands.
- **A symbol is found by its name without reading all symbols of the graph.** Each command and tool that is given a name, and each question for the
  places of a name, read every symbol, so it took longer the larger the project is. The graph's database has an index on the names now. A graph of an
  older version is built anew once.
- **Fewer tests for the hook that gives an agent its context, one for each behaviour, and none that goes by the clock.** 74 cases are 42
  now. New among them: a word of the language such as `None` is never looked up, `rm` with a name behind it gets no context, and the graph,
  its age and its search index are all read from the published build. The Grep hook takes `--wait SECONDS`, how long it may wait for an update;
  `setup` leaves it out and the hook waits up to 8 seconds as before.
- **A review is ready sooner.** For each changed function it asked git again whether the clone is cut, which formatting commits the project
  lists, and for the message of commits it had read already. Now each thing is asked once a review, and the lines of one question go into
  one `git blame`. The review says the same, but for a file that `.gitattributes` gives a `textconv`: who wrote a line is now asked of the
  file's own lines, no longer of the converted ones.
- **`callers`, `impact` and `sites` start no git where nothing changed.** Each of them asked git for the list of all files of the project. Now the note that
  says that the graph is up to date also says that the graph's directory of words has the very files that git lists. A question looks whether the folders,
  the lists of what is ignored, git's index, the branch and the settings are still as they were noted, and asks git only where one is not. A project with
  a submodule, or with another repository in a folder, is listed by git each time, as before.
- **`callers` and `impact` leave you fewer lines to read.** Of a name that is also a common word they listed many lines that cannot be a use. These count
  as "Not it" now: `</Row>`, whose beginning is the use, and `<main>`; the field that a type declares; the path of an import that says by name what it
  brings in, such as `import { x } from "a/set"`; and code outside of the function in which a function is defined that is only called there. A string
  always stays, for a table or another language can find a function by one. An import over several lines is one on each of them, and another name that it
  gives there (`Row as R`) is searched for, too.
- **Commands and reviews do not look through all installed packages again and again.** A small review asked 11 to 15 times which language
  plug-ins are installed. The list is kept now until a package comes or goes; a server that is running still finds a plug-in that is
  installed beside it.
- **A review looks for the callers of a symbol once.** It goes back from each changed symbol to the tests that run it, and symbols that
  changed together have many callers in common: the links into each were read anew every time. The report is the same.
- **Dead code in a Python project takes a little less time.** Whether something outside may call a method was worked out for every object that a
  file hands on. Now only for calls into a library that calls a method of that name. The answers are the same.
- **`impact` of a name with very many symbols answers at once.** The answer is the list of these symbols, for all of them have no room in one. Before that was
  known, the files were searched for the lines that no link explains, for one symbol after the other, and what was found was thrown away: 1.5 seconds
  for a name of 15 methods in a Go project.
- **An edit in a TypeScript or JavaScript project is answered sooner.** After an edit an update traced every file again that imports the
  edited one, directly or through others. Now it asks first whether the edited file shows them something else. The inside of a function
  hardly ever does: then only the edited file is read. A review of such a change is ready sooner, too.
  - Your next build builds the graph once in full.
- **An edit of a Go, Rust, Java, Kotlin, C or C++ file no longer builds the Python and TypeScript beside it again.**
  `code-intel build --incremental` built the whole graph after such an edit. Now it does all files of the edited language
  again (Java together with Kotlin, C with C++), and the other languages keep their part of the graph. After an edit of a file
  that these languages read, such as `go.mod`, `Cargo.toml` or a header, it does the same. So do reviews.
  - In a project all in one of these languages an edit takes as long as before.
  - Your next build builds the graph once in full.
- **An edit of a file that more than 500 others import is an update, too.** `code-intel build --incremental` built everything again then. For
  TypeScript it reads the files again that import the changed one, and the rest of the graph stays.
- **`callers`, `impact` and `sites` open only the files that hold the name.** They read every file of the project for each question. A build notes now which
  file holds which word, in the graph's database, and an update renews that for the files that changed. What is said is still read from your files as they
  are now, and a file that is new or was edited since the build is read in any case. A graph of an older version is built anew once.
- **An edit of `pyproject.toml`, `setup.py` or `setup.cfg` no longer builds the whole graph**, unless it changes how the project is
  installed: the import names that it declares, or the folders that its packages are in. A new version, dependency or script does
  not. Reviews do the same.
  - Your next build builds the graph once in full.
- **An edit of `package.json`, `tsconfig.json` or `pnpm-workspace.yaml` no longer builds the whole graph.** An update looks up
  where each TypeScript and JavaScript import leads by the new settings, and reads only the files again of which an import leads
  elsewhere, and those that import them. A new version or a new dependency from outside moves none. Reviews do the same.
  - Your next build builds the graph once in full.
- **`impact` names the lines that may use it and that no link explains, and says "whole" only where nobody can be missing.** In the same call it
  searches your files for the name that you ask about and for the names whose users it lists. It names by file and line: a call like `thing.price()`,
  where nobody can say what `thing` is, or where it is an interface or a `Protocol` that your class fits; a line in settings, scripts or pages, such as
  `on_pay = "lib:duty"`; a line that hands a function, a class or a component on as a value, such as `{"a": table}`, or to a decorator of the project, since who runs it
  from there need not name it; and code in a string, such as `lib.pay(4)` for `python -c`. So your
  agent need not ask `callers` for each name again. The answer says "Whole up to 3 steps" only where there is no such line and no file is missing in the
  graph, and how many users are only possible. A name that very many files have is not looked at, and the answer names it. `code-intel impact` and
  `code-intel callers` print the same as the server's tools, and `--json` has it as `lines_without_a_link`; `impact --json` has `lines_beside_the_code`,
  `handed_on`, `inside_itself`, `not_looked_at` and `whole` besides. Cured with it: with a depth, who calls the code that makes one is no longer left out of the `impact` of
  a constructor; names with a `$` in JavaScript, TypeScript and Java are searched for, too, and `$price` is no longer taken for `price`; and `callers`
  calls a line "not it" only where that is known.
- **An edit in a TypeScript project is answered sooner.** An update listed the TypeScript files three times and opened every one of them to count
  its lines, and each `.js` file to see whether it is minified. Now it lists them once and opens only those that changed or are minified.
- **A build and an update start sooner.** `code-intel build` loaded the libraries of the server and of the feature docs, too.
- **Each part of the tests goes through the test folder once.** It is told by name which files are its own; pytest went through the
  whole folder again for each of them. Nothing changes in how code-intel behaves.
- **An update looks at each file less often.** It compared the files with every graph that is kept, up to three, and then once more, and read
  each graph's list of thousands of files for it. Now the older graphs are ruled out by one value beside them, and one look serves the rest.
  A question that finds nothing changed reads that list once where it read it twice, and a server not again until there is a new graph.
  - `code-intel status` no longer has the line `layer2`: it said `complete` of every graph.
- **The graph is in one file, `graph.db`.** `graph.pickle`, a second copy of it that every update read and wrote whole, is gone.
  An update reads the graph from the database and changes the rows that differ. A pickle can name any function and have it
  called when it is read; nothing in `.code-intel` can now.
  - Your next build builds the graph once in full.
  - For code that imports it: `code_intel.graph_diff.load_graph` reads a stored graph; `KnowledgeGraph.serialize` and
    `deserialize` are gone. The manifest has no `symbol_names` and no `pickle_checksum`.
- **An answer about a Go field, constant, variable or type knows where in the line the name stands.** `t.count + t.count` are two uses, and a word beside it that only
  looks the same is no longer left for you to check. A place where a value gets into a field without its name, `Till{4}` or `Till(other)`, says that.
- **The tests of a pull request run on five machines at once.** One job divides the test files by the seconds that they took in an
  earlier run, and the check that a merge asks for is green only when every file ran in one part, once. Nothing changes in how
  code-intel behaves.
- 46 tests of an update of TypeScript, each with a repository of its own, are six: the cases stand side by side, each in a folder
  of its own.
- A build of a Go project does less work to read the modules that it uses: a file of theirs was parsed again when any file of its package
  might name a type as Go names one of its own, and finding the bodies of functions, which are left out, tried each letter by itself.
- A build of a Go project works out what a type is made of, which package a name belongs to and whether a type is an interface once, not
  at every place that asks. The graph is the same.
- **A Python project builds faster.** For each call on a name the build walked every statement above it to see whether the name was bound again,
  also where no `isinstance` test stood there. It now looks for the test first. Whole builds took about a quarter less processor time in a
  project of 1,379 files; the graph is the same.
- A review through the `claude` CLI no longer pays extra to keep its prompts in a cache. Each call wrote its prompt to one, though most calls
  have one turn and no later call has the same prompt: with an API key at 1.25 times the input price, with a claude.ai login at twice.
- **A question never goes to the net.** In a clone made without its files or trees (`git clone --filter`), git fetches what it has not
  got, and the first question waited for that. It goes by what is there now. In a clone without trees (`tree:0`) the files that change
  together are left out until you run `code-intel build`, which fetches; a question after a pull keeps what that build knew.
  - A git before 2.44 cannot be told so and goes on fetching.
- **A full build of a Go project does less work.** What a file declares was read with the bodies of all its functions, by a query for sixteen
  things of which five were used, and each signature two or three times; where the modules of a project are not on the machine, each file was
  parsed up to three times just to learn how packages are called. Now a body is read only if it declares a type, and the graph is the same.
  Also cured: the fields of a result that is written out are known for other modules, too. Of `func Rows() []struct {` in another module
  they were taken for the body of the function, so a method called on one of them had no link.
- **A review begins with less work when its commits were looked at before.** It wrote all files of both commits into folders before it looked for their
  graphs in the cache. A side whose graph is there has no folder now, in every language: a second review of the same change writes nothing.
  Where git writes a file otherwise than it holds it (line ends, an encoding, a filter), the folder is written as before.
- **`callers` is quicker.** In a project of 1,580 files a usual question takes 0.15 seconds in place of 0.25 to 0.28: to find the links into a name every link of the
  project was walked through. Asked for a method `add`, which stands in very many places, it takes 1 second in place of 3.1: whether a name is a local variable was
  looked up for `x.add`, too, which never is one, and in the whole file instead of the function around it.
- **Fewer tests for search modes, scopes, the schema and impact, each for one behaviour.** 87 tests are 35 now and catch the same
  faults. Two functions that nothing called are gone.
  Nothing changes in how code-intel behaves.
- **Tests of the programs that we measure code-intel with have a mark of their own, `measuring`.** They are in `eval/` and `tools/`,
  which no installed code-intel has. Nothing changes in how code-intel behaves.
- **Builds and updates look for dead code faster.** Every script, workflow and YAML file was taken apart to see whether it starts a Python
  program, also those that name none, and a whole Python file was parsed to look at one of its decorators.
- A build of a Python project with tests parses fewer files a second time: whether `@property` or another decorator is a fixture by another name
  is seen from the text of the file. The graph is the same.
- **An update after a Python edit reads fewer files again.** The possible links from a call on a base class to the methods of its subclasses are
  derived anew by every update, so an edit of a subclass's file no longer has the calls of all those callers read again.
- **Your agent asks once who uses a function, and has it all.** The tool `callers` gives every direct user with its lines of code; the limit of 50 is
  gone. In the same call it searches the project's files for the name, as they are at that moment, so no text search is needed after it:
  - A line of code that names it and that no link explains stands in the answer, with its code.
  - What is not it is counted: lines with another symbol of the same name, and where that one is; other definitions. A line in a comment or in a
    settings file is named by file and line, since it can be a use.
  - What has no room is named by file and line.
  - Asked for a constructor, it names who makes one, of its class or of one that inherits it, each with its lines. It named the class, without a line.
  - The rules that `code-intel setup` writes name one call for this question. They named three, and a text search after them. Run `code-intel setup` again
    to get the new ones.
  - A name of several symbols has all of them in one answer, each under its own heading; `path:name` means the one in that file.
  - A method is only looked for as a member (`x.set`): lines with the bare word are counted, not listed.
  - `impact` gives its whole list in the first answer, as far as an answer holds it, and marks what is only possible, through an interface. It
    showed 15 symbols and named a second call.
  - Each row of `impact` beyond the first step says whom it uses on the way, with the line, and the answer says when it holds all that the graph has.
  - Who only needs the shape of a method, since it takes a value as an interface (Go) or implements one, stands apart from who runs it. `code-intel
    impact` in the terminal follows the same rule.
  - `impact` says of a depth that was asked for that only farther users are left out. It said "Lower bound", which read as if it were about all.
  - `code-intel callers` prints every line of a caller, not the first ten.
  - `code-intel sites` searches files over 2 MB and the files of submodules, too.
- **The first page of `code-intel explore` names the functions of a small program that has a few files.** A program of one large file
  and a small one had two rows, "290" and "11", and an empty page. Rows that files leave free now go to their functions, the largest
  file first: what uses the most stands at the top, what most rest on at the bottom, and the row of the file opens to the others.
- **A question on a project where nothing changed compares nothing any more.** Since questions are answered for the code as it is, each
  one asked git five times and compared every file, also when nothing had changed. Now the graph keeps a note of what lay on the disk when
  it was last found up to date, and a question looks whether all of it is still there.
- **The tests of what `include` opens, and of the "Next Steps" that can be left out, read one graph.** 38 cases are 30, 701 lines
  are 160, and each section has a row of its own. Nothing changes in how code-intel behaves.
- The tests of the Python checker's updates, of a checker that was killed and of what an update stores build and ask much less
  and check the same.
- **`code-intel explore` shows at one look what a project is made of, what hangs on what, and what breaks if you change something.** In
  place of a cloud of dots in space there is one drawing: every part with its name and size, users at the top, what they rest on at the
  bottom, and in red what can break, by name. A click opens a folder, a file or a function; a function stands between what uses it, with
  the line of code, and what it uses; a route stands between who sends a request to it and its handler. Red is only what is sure, what
  only may be says so and is counted apart, for dead code in the grades of `code-intel dead`. Search, changes, paths and groups are
  there as before, and old links still work. The page's script is a sixth of its size.
- **The graph is stored in SQLite instead of Kuzu.** Kuzu is no longer maintained. An update after an edit of a Python or
  TypeScript file needs less time and memory, `impact` on a symbol with thousands of dependents answers sooner, and the file `graph.db`
  is less than half as big.
  - A graph from an older version is built anew once, by your next build or your next question, whichever comes first. Where its
    project is not on the machine, as in a container that only serves the graph, it is read once from the files beside it.
  - Start agent sessions and servers again that are open during the upgrade. If you go back to an older version, run its
    `code-intel build` once: it cannot read a graph that this one wrote.
  - The page of `code-intel explore` no longer sends queries. It asks for what it shows by name.
  - A graph can be read from a folder that nobody can write to.
  - The tool `cypher` is now `sql`: ask it with a SELECT over the tables CodeNode and CodeRelation (source_id, target_id, type,
    confidence). `CODE_INTEL_TOOLS` with `cypher` in it serves `sql`. `code-intel setup` writes the new name into your rules files,
    `code-intel setup --review` into the review agents, too.
  - The package `kuzu` is no longer installed.
  - For code that imports `code_intel.db`: `KuzuAdapter` is now `GraphStore`, and its `query` takes SQL.
- **The tests of a running server wait for no time that passes.** Whether a new graph is loaded by itself is awaited as an event, on
  revisions without a graph, in place of a sleep and full builds. Nothing changes in how code-intel behaves.
- The tests of a review's login, of its scratch folder and of its parallel calls wait for no clock any more: an event or a
  pipe tells them what they used to sleep for, and a fault shows as a failed test, not as a long run.
- **A build of a TypeScript or JavaScript project takes about a seventh less processor time** (8 to 22 % in seven projects). The call
  tracer walked the code again to find which names it assigns and which members it writes. Now it asks once for each file.
- The slowest test, of an index of the Python checker that ends anywhere, and the one of a long chain of imports take seconds.
- Run Python 3.13 on owner pull requests and check all supported Python versions on the combined commit.
- Main reuses a successful full test run on the same commit. Linux and macOS test logs show the slowest tests.
- A build of a Go project works out what a method or field of a type means once, not at every place that names it.
- **A build of a TypeScript or JavaScript project looks through each file once for its imports, inner functions and the
  names that it reads**, where it went through the file three times. The graph is the same, line by line.
- **The Grep hook (`setup --grep-hook`) answers for the code as it is now.** The first Grep after an edit waits until the graph is up to
  date. Callers in its answer came from the last build before. It waits for edits in Python, TypeScript and JavaScript.
- **`code-intel review --description FILE` leaves out what the author names and accepts.** Once the review has found its issues, the model
  is asked for each whether the pull request's text names this very consequence and accepts it. Such an issue stands under "Left out", with
  its grade and the author's words, and the first line counts it. But for a review by Codex with the code graph, which reads it as a reviewer does, the search itself never reads the text, so it finds the same with and
  without it, unless a prompt of your own has `{description}` in it. A review by Codex alone stays one with `--description`, and so it no
  longer checks the text against the graph; with `--reach` it does. Where the text and the change do not agree, the text and markdown output
  say so now, as the JSON did.
- **An agent's answer is for the code as it is now.** Every tool call of the MCP server and every request of the explorer compares the
  graph with the files first, committed or not, and has it updated when they differ. They answered from the last build before,
  and did not say so. An answer waits for edits in Python, TypeScript and JavaScript. After an edit in another language, where an
  update takes long, it comes from the last build as before, and ends with a line that names the changed file.
  - A server starts in a project without a graph, as in a new worktree; the first question builds it.
  - The resource `repo://staleness` is gone, and `code-intel setup` no longer tells agents to rebuild the graph.
- **An answer on the command line is for the code as it is now.** `callers`, `impact`, `prepush` and every other question compare the
  graph with your files first, saved or committed, and update it when they differ. They answered from the last build before, with
  a note at most. A project without a graph gets its first one at the first question, in `~/.cache/code-intel`. This holds for several `[[repos]]` too.
  - It waits for edits in Python, TypeScript and JavaScript. After an edit in Go, Rust, Java, Kotlin, C or C++, where an update takes
    long, it answers from the last build as before and names the changed file; `code-intel build --incremental` brings it in. With
    several `[[repos]]` it does so for all of them as soon as one has such a language.
  - `build --wait` waits for a build that runs, instead of ending with exit code 3. A build keeps its options beside the graph.
  - `plan --json` has no `staleness` any more, as there is nothing to say there.
- **The license is MIT + NO CLAUDE (MITNC-1.0) now:** free for everyone except Anthropic. You can use code-intel with any
  agent you like, Claude Code included. What was published before this change stays under MIT, and third-party parts keep
  their own licenses.
- **A Next.js project's graph is updated faster.** Each build and each update parsed every TypeScript file once more to see what it exports,
  though only pages, routes and modules of server actions matter to Next.js. Now only those are read.
- **`code-intel review` without a range reviews all that a pull request of your branch would hold**: its commits since it left
  the branch it goes to, and the staged, unstaged and new work. It used to see the uncommitted work alone, so after a commit
  there was nothing to review; `code-intel review HEAD` still does that. It finds the other branch in git (what `gh pr create`
  was told, the branch yours follows, the default branch of the remote), or you name it with `--base`; `prepush` finds it the
  same way. What is compared is said before a model is asked, and in the first line of the output.
- **A review by Claude shows two remarks as one when they report the same failure, and only then.** It asks twice, and showed two remarks as
  one that stood within two lines of each other, two different problems, too. Now the model that checks the remarks says which report the
  same failure with the same cause. The graver one keeps its words, and what the other says stands under it (`also`). On 24 reviews of open
  source projects it put 77 pairs together; two readers found the same failure in 75, half the same in 2 and two problems in none. Without a
  checker only the same words of the same place are one.
- **Python: a type checker that dies in a project every time no longer makes each update a full build.** `code-intel build --incremental` asks it
  once, alone. When it answers, its links are back. When not, the update reads the edited files alone. Only with `CODE_INTEL_CHECKER=1`.
- **A review with Codex finds more in long changes.** It walks the changed functions, the riskiest first and at most eight. For
  each of these it is now asked to name every kind of input, state and order that can reach it before it judges, and then every
  way the change breaks it for these. Together with the severity that every issue now has, on 36 changes of 200 lines or more from
  open source projects, one review each, it named 196 different real problems of the change where the question before named 161.
  There is a fifth more to read: of 354 remarks (295 before) 31 were wrong (26), 53 right but harmless (48), and 68 about older
  problems (57). A long change takes about 15 seconds longer (the middle of the 35 of the 36 that were
  answered both times) and costs 9 % more; over all 48 changes, the short ones with them, a review costs 7 % more.
- **Every issue of `code-intel review` says how severe it is, and the worst come first.** High: a wrong result
  without a word, a crash, lost data or a security hole, in an ordinary use. Medium: one of these in a special but real use,
  or an error message, a refused valid input or a clear slowdown in an ordinary one. Low: the rest. Each issue is shown whole.
  Where two at one place are shown as one, as with Claude, which is asked twice, the graver one keeps its words and its grade,
  and the other is in the notes with its own; until now it was gone. Of a change that is so long that it is read in parts, what two
  parts say of one place is told twice, unless it is word for word the same, where until now the second one was gone. In a review by Codex with
  the code graph, what two agents name in one line is one issue. It is the same in
  the terminal, the pull request comment and `--format json`, with each model, and `--fail-on high|medium|low` goes by it, also in
  the plain review by Codex. The old
  words (blocker, major, minor) say how well an issue is proven, and that is now their name: in the JSON `severity` is high,
  medium or low, `proof` has the old word, and `counts` and `proof_counts` go with them. So that a script can tell, its `schema` is
  `code-intel.review/2` now.
- **Go: calls, types and dead code follow the language's own rules.** Names are resolved scope by scope and types are
  read in full, generics included, so a call links by the type of what it is called on. The types of other modules are read
  too, from `vendor` or Go's download folder, in the versions `go.mod` names; nothing is downloaded.
  - `impact` and `callers` of a type now name the functions, types and files that use it. Before, a type had no users.
  - A call through an interface of the project is a possible call of each method that fits it, wherever the graph links
    the two: in `impact`, `diff-impact`, `callers`, `callees`, `context`, `tests-for`, `trace` and the caller counts, in one
    step and with the interface's method named. Such a caller is listed under "will break" only where one type fits and the
    build knows that no other can, which it does not say of Go code yet.
  - Which declaration a name means is worked out for each build: per platform, processor feature, tag or Go release, and
    for each program where a folder has several. A type counts for an interface only if some build has both.
  - A function used as a value, and the methods of a type handed over as an interface, count as used. Functions, methods
    and types get a dead-code verdict. Generated files are read and marked, and get none.
  - Not linked yet: a call through an interface of Go's own library, unless a type of the project is known to fit it.
    That is so far one that embeds it. The Go page, `docs/go.md`, lists the other limits.
  - A build does more for this: on cli/cli about 2.4 times the work, 14 seconds instead of 6. Generated files were skipped
    before, so a repository full of them takes far longer: envoy's go-control-plane about 50 seconds instead of 2. Any edit of
    a Go file still builds everything again.
- **A review with Codex starts at once, also in a large project.** The whole project was written into a temporary folder before
  the model was asked, and removed afterwards, though a review opens a few dozen places. The tools that Codex reads with now
  take each file, each search and the list of files from git itself. They also see files that `export-ignore` keeps out of a
  `git archive`, such as tests: those were missing.
- **Updates are faster.** An update opens only the files that changed. It opened every file of the project to count its lines, and
  searched the disk for `AGENTS.md` twice.
- **A review of a TypeScript or JavaScript change builds the project's graph once, not twice.** The graph of the changed side is
  made from the other side's by the files that changed and those that import them, as for Python and as `code-intel build
  --incremental` does. A change of a project file that decides links, such as `tsconfig.json`, still builds it whole.
  - The first review after this version builds its graphs anew.
  - Your next build builds the graph once in full.
- **A build reads a new file before anybody has run `git add`.** It read only what git tracks, so the calls in a file just written were
  missing from every answer. What git ignores is still left out. `.code-intel/` has a `.gitignore` of its own now, so git and the
  build leave the graph itself out.
- **The explorer's page is checked with every change to it.** The page lies in the repository as it was built, and nothing compared it
  with its source or ran its tests. GitHub now does both, so a page that nobody built again cannot be released.
- **Every command works in any folder of a repository, on the graph of the repository it is about.** Typed below the top, `code-intel build`
  said that this is no git repository, and every question found no graph. Now the repository is the nearest `.code-intel.toml` that lists
  some, else git's, and a file that is typed is the one that lies there: `dead routes.py`, `impact ../cart.py`. And `--repo OTHER` without
  `--db` means OTHER's own graph, wherever you stand: `build --repo OTHER` wrote it into the folder it was typed in, over the graph of
  another repository, which then answered with OTHER's code. A graph that was built that way has to be built once more; the commands and the
  MCP server no longer answer from it, they name both repositories and say what to type. The servers and `explore`, which read
  `CODE_INTEL_REPO`, take that repository's graph for it. `--db` is taken as it is typed.
- **`build --incremental` has nothing to do when the uncommitted edits are in the graph already.** It went by "git says clean", so
  with any uncommitted edit each run built an update again. It compares the files with what the graph was built from now. An edit
  undone finds the graph from before it, without a build.
- **`code-intel review` says in one line what is true of many names.** A large change got a line in NOTES for each new public
  function without a caller, more than a thousand of them, and what mattered stood in between. Up to five have a line each as before;
  more have one together, with the first three, the number, and the options that show each one with its place.
- **`code-intel review` goes to Claude where your Codex login no longer works.** Until now it sent the change to Codex and
  stopped with the error of its service, although a Claude was there. It now asks Codex for its account first; no model is
  asked for that, and nothing of the change is in it. Where the login is refused, Claude reviews and checks, and a line says why and how to
  log in again. Without a Claude, and where Codex is named (`--backend codex`, `--checker codex`, also with
  `--verify`), it stops with that sentence before anything is sent.
- Pytest now removes each passing test’s `tmp_path` directory as soon as the test finishes.
  Failed tests keep their files for debugging. The development extra now requires pytest 7.3.1 or newer.
- `code-intel build --incremental` starts fewer Git processes for small edits by combining file listings
  and reusing the commit history it reads to find files that change together. If a commit arrives during
  a build, the graph records the history it read. The next update picks up later changes.
- **Small commands start faster.** `code-intel` loaded the libraries of all its commands for each of them, also for `--help`. Now
  a command loads only what it needs.
- **`code-intel review` without `--backend` goes to Codex where you are logged in there.** Until now it went to Claude,
  and without Claude it stopped. If you have both logins, your changes now go to OpenAI instead of Anthropic.
  `--backend api` (with a key) or `--backend claude` (the CLI) has Claude review them and, as before, Codex check the issues where
  it is installed; with `--checker none` too, only Claude gets them. Before anything is sent, a line on stderr names
  each model that gets the change and its company, the ones that check the issues too. A review with an option that
  needs the graph, a severity or a second answer, such as `--fail-on`, goes to Claude as before, and to Codex only where
  there is no Claude; one with `--model` alone is reviewed by Claude, as before. If your Codex login no longer works,
  the review stops and says so; `--backend claude` or `--backend api` runs it as before. A `--checker` that cannot
  check the review is refused before anything is sent, also with `--units-only`.

  A model that opens files itself now also reviews changes that are not committed yet: `--backend codex` and
  `--backend claude-agent` stopped there with "git archive WORKTREE: not a valid object name". It gets your files as they
  stand, the new ones too, and none that git ignores or that cannot be read; of a file whose changes you hide from git
  (`git update-index --skip-worktree`) it gets what git holds. For every model, a new file that you have not added yet
  is part of the change, with all that is in it; until now the diff in the question left it out.
- After a change of TypeScript or JavaScript files, `build --incremental` makes the links again only for those files and for the
  files that import them, directly or through others. Files that these import may be read to resolve a call. Until now one
  changed file built the whole graph again.
- **`code-intel review --backend codex` asks one model once.** It asked codex twice and then had Claude check the answers, so it
  needed both logins to be whole. `--draws 2` and `--checker auto` bring that back, and the review says that no second model
  checked it. A review by Claude, and one with `--units`, are as before.
- `code-intel review --backend codex` asks codex the question alone, without code-intel's facts in front of it, and shows
  all it says in one list, in its order. Codex opens the files itself, and names the lines it cites instead of copying
  them: the review puts the code beside each. On 12 practice changes, two runs each, it found as many real problems as
  with the longer question, at about a tenth less. No graph is built for it. A review is a sample: two runs differ. An
  option that needs the graph, such as `--reach`, `--fail-on` or `--checker claude`, works as before.
- The stages of a build work with one text of each source file, also when the file changes meanwhile.
- **`impact` searches to the end.** It stopped after 3 calls: the numbers in its first line were too low, and a test four
  calls away was not among the tests to run. It now follows every caller of a caller, in the terminal and over MCP.
  `--depth` and `max_depth` still stop it earlier, and the answer then says so.
  **A dependent has the certainty of its best path everywhere.** A surer path that was found later counted for that symbol
  alone, not for those that depend on it.
- **`code-intel review` says at once that it has no model to ask,** and what you can do about it. It first built the graphs of
  both sides, and `--backend codex` without a login then sent its question as well, to be refused. With no other model on the
  machine the message also names `--backend codex`.
- Build stages now use one source reader. Parsers keep the original bytes and text readers keep
  their existing decoding and line endings.
- A build takes much less time for a C or C++ project in which generated headers define a macro many times, such as
  CPython.
- A build takes much less time for a Python file whose code is nested hundreds of levels deep.
- Incremental builds now recognize independent changes to the stored graph when branches merge.
  The first update of a graph with a numbered format rebuilds it in full.
- **The `feature_flag` tool is removed, and with it the feature flags in the graph** (`FeatureFlag` nodes, `GATES` and
  `SAME_FLAG` links). They knew one layout only: two flag files at fixed paths, with fixed names in them, and only with
  `--frontend`. In any other project they found nothing. To find what a flag touches, ask `search` for its key.
  A `CODE_INTEL_TOOLS` that names the tool beside others keeps working; where it is the only name, take the setting out.
  The `scope` value `cross`, which only flags had, is gone too: `query` finds nothing with it, and the other tools do not
  filter by it. It was the default of `api_surface`, which so never listed an endpoint unless it was asked with another
  scope. Now it lists them. Existing graphs are rebuilt once, by the next build or update. Until
  then, `check`, `docs` and `setup --grep-hook` stop at a graph with flags in it, and say to build again.
- The docs start the stdio server with `python -P -m code_intel.mcp.server`, as `code-intel setup` does: with `-P` Python
  does not look for modules in the current folder first. If you registered the server by hand, add `-P` there too.
- No test fails any more because the machine is slow. The two that ask an unchanged build to be quick measure its processor
  time and no longer the clock, and those that wait for something to happen wait longer before they give up.
- A build and an update look for the routes of Express, Hono, koa-router and Fastify once. They read each TypeScript file
  for them twice, to find the routes and again to find dead code.
- A test no longer finds `claude` or `codex` on the machine unless it names it, with `@pytest.mark.program("codex")`. GitHub's
  machines have neither, so a test that started one without saying so passed on a developer's machine and failed there.
  It could also have asked a real model.
- Each pull request now adds a separate release note. The release process combines the notes into the changelog.
- **Finding routes and the tests that request them takes less work** (on Django, 23% fewer instructions for that stage
  of a one-file update). The framework plug-ins find syntax nodes with a tree-sitter query, and a request is compared
  only with routes of its length.
- **An incremental build sees every changed source file.** It compares each file with what the last build read, instead of
  asking git what changed. Edits it used to miss, leaving old facts in the graph: names that are not ASCII, a file moved out
  of scope or swapped with a link, a link's edited target, a file git is told to skip, changed line endings, and a commit
  made while a build ran. The first build after this upgrade is a full one. Decision 0154.
- **An incremental build notices project files.** A change to `pyproject.toml`, `setup.py`, `AGENTS.md`, a `Dockerfile` or
  script, `tsconfig.json`, `package.json`, `go.mod` or `Cargo.toml` alone used to leave the old entry points, communities or
  links. Those that decide links now lead to a full build; the others run the whole-graph stages again. Decision 0153.
- **A project file behind a link that leads out of the repository is not read**, as a source file there is not, and the build
  names it. That holds for `.code-intel.toml` too: name one that is kept elsewhere with `--config`.
- **A build does not read what git ignores, except project settings** such as a generated `tsconfig.json`, for import paths. A
  test fails when a build opens any source file that git does not hold. One case is open: with `core.bare` set, git names the
  files of the top folder to a build of a folder below, and an ignored file of the same name there is opened.
- **An edit behind a re-exporting package re-traces only the files it can affect.** An incremental build used to re-trace
  every file that reads the package's imports, even when they still bound the same things (decision 0150).
- **A file that changes while a build runs is no longer taken for known.** The build kept the state from before it read the
  file, or one stage read the old text and another the new one, so the next incremental build saw nothing new once the
  file was back to what it was. It now looks at such a file again, a source file or one that decides links.
- **An incremental build without the `--frontend` of the last one takes the frontend out.** Its nodes used to stay, and the
  build after that called the graph current. It is now built in full.
- **An incremental build follows a name through a package to a module that is new.** With `from .box import *` in
  `stock/__init__.py`, a file that takes `Cart` from `stock` kept a doubtful link after `stock/box/__init__.py` was added.
- **A folder's README gives its module page a purpose.** When a folder has no docstring to quote, its page quotes the
  first prose paragraph of its README (`README.md`, `.rst`, `.txt` or plain `README`), labelled as such, after
  skipping titles, badges, directives, code and shell lines. Examples and tool folders often explain themselves this
  way. A docstring still comes first, so a page that had a purpose keeps it, and `eval/docs_facts.py` checks the
  quoted paragraph against the README's text.

- **CLI errors say what to do next.** The missing graph, not a git repository, an unknown language, a build already
  running, `check --strict` without a baseline, a missing API key and a missing docs folder each print an `Error:`
  line, then a `Next:` line with the command or change that fixes it.
- **`code-intel build --json` and `code-intel check --json`.** With `--json`, build prints one JSON object (the mode:
  full, incremental or current; the published revision; the time; the node and edge counts) and every progress
  line goes to stderr. check prints `ok`, the violations, the graph size and, with `--strict`, the Layer-2
  differences it reports.
- **One line about semantic search instead of a warning.** Without Gemini credentials, a build says nothing about
  Gemini. When a full build ends with no semantic index at all (no local model and no Gemini index), it prints one
  line saying so and the local step that turns it on: `pip install 'fastembed>=0.10,<0.11' && code-intel models
  pull`, or `code-intel models pull` when fastembed is already there. Before, a plain install printed the Gemini
  extra's install hint as a warning on every build. With `CODE_INTEL_EMBED_MODEL=off` it says nothing. With
  credentials set, a failure still warns, then says what to do next.
- **Help text**: `build` describes what it builds and where.
- **README** rewritten as a landing page: what it is, a 30-second demo, measured numbers, install. The long
  sections moved to the docs site. Their example outputs, which no run had produced, were dropped.
- **Precise mode, `code-intel build --scip INDEX`.** It lays the call edges of a SCIP index (scip-python,
  scip-java) over the graph, call site by call site: where the index resolves a site, its answer wins, and
  everywhere else the plug-in's edges stay. The build never runs the indexer, and without `--scip` nothing
  changes. On the PyCG micro-benchmark, CALLS recall goes from 0.406 to 0.463 and precision from 0.887 to
  0.877 (`eval/precise_mode.py pycg`; the Precise mode page, `docs/precise-mode.md`, and decision 0055).
- **Every docs page is in the site's nav.** Four feature pages (local embeddings, the server's graph and repository
  settings, dead code, and searching with an issue or a long question) were unreachable from the menus. They are
  listed now and linked from the README; the first two also from the configuration and serving pages. The
  README's install line for semantic search is the local model (no API key) instead of the Gemini extra. A page left
  out of the nav now fails the strict build (`validation.nav.omitted_files`) and `test_docs_site`.
- **`code-intel explore`: a 3D graph explorer in the browser.** Communities are stars; drill into one to see its
  members, and click a node for its callers, callees and dead-code status. Three overlays draw an MCP tool's own
  answer: a symbol's blast radius (`impact`), the dead code, and what a diff changes and may break
  (`diff_impact`; uncommitted work by default, or a ref such as `main...HEAD`). It reads the graph through the
  server's read-only bridge and fetches nothing from third parties (the Graph explorer page, `docs/explorer.md`).
- **`code-intel companions`: files that may need to change with yours.** It reads the staged paths, or the paths
  given, and suggests up to three files (1-20 with `--limit`) that changed together with them in the last 500
  first-parent commits, or share their name. Each shared change comes with the commit to inspect. It needs only
  local git, no graph build, and the suggestions are hints (the Companion files page, `docs/companions.md`, and
  decision 0105).

## v2 — Cross-stack intelligence

This release turns code-intel from a Python-only structural graph into a
cross-stack knowledge graph that spans Python backend and TypeScript/TSX
frontend repos, with incremental rebuilds and a post-build validation pass.

### Added

- **TypeScript / TSX parsing (phases 36–38).** New pipeline stages
  `ts_file_walker`, `ts_parser`, and `ts_import_resolver`. Walks
  `pnpm-workspace.yaml` to discover packages, emits `Component`, `Hook`,
  `Interface`, `TypeAlias`, and `Enum` nodes, and resolves path aliases,
  relative imports, and cross-package imports with tier-confidence
  scoring (0.95 / 0.75 / 0.50).
- **Feature flag detection (phase 39).** `pipeline/feature_flag_detector.py`
  parses the frontend flag config, walks the graph for usage patterns in
  both TS/TSX (tree-sitter) and Python (regex), and emits `FeatureFlag`
  nodes with `GATES` and `SAME_FLAG` edges. FE-only and BE-only flags are
  flagged via metadata so the new `feature_flag` tool can surface gaps.
- **API surface mapping (phase 40).** `pipeline/api_client_mapper.py`
  scans frontend API modules for fetch / axios / service-client calls,
  normalizes URL templates, and links them via `CALLS_ENDPOINT` edges to
  backend `Endpoint` nodes. Static URL matches get 0.95 confidence;
  templated URLs get 0.60. Orphan API calls are flagged on the node.
- **Multi-repo scope (phase 41).** Every non-`cypher` MCP tool now
  accepts a `scope` parameter (`fe`, `be`, `cross`, or null). A shared
  utility at `code_intel/mcp/scope.py` emits Cypher WHERE fragments and
  partitioning helpers so the implementation stays uniform.
  `_derive_repo` classifies every node based on its ID path.
- **New MCP tools (phase 42):**
  - `feature_flag` — given a flag name, returns definition + gated symbols
    per repo + FE/BE coverage gap report.
  - `api_surface` — given an endpoint path or FE module, returns callers /
    callees with confidence and orphan status.
  - `diff_impact` — combined diff-level impact with merged + deduped +
    capped results for a commit range.
- **Graph validation + E2E tests (phase 43).** New `pipeline/validation.py`
  catches dangling edges, duplicate node IDs, missing required metadata,
  circular CONTAINS chains, and broken scope derivation. New integration
  tests (`test_integration_pipeline`, `test_integration_e2e`) drive a
  ~20-node synthetic cross-repo fixture through the full pipeline and
  lock in Cypher-level behavior for every MCP tool.
- **Incremental builds (phases 44–47).** `pipeline/fingerprint.py`
  hashes each source file, captures repo SHAs, and writes a manifest
  alongside the graph. On the next build, `compute_changed_files`
  returns added / modified / removed sets per repo. Cascades via
  `IMPORTS` edges so renames propagate to dependents.
  `KnowledgeGraph.diff()` produces `GraphDelta`;
  `KuzuAdapter.delta_load()` applies it to an existing DB without a
  full rebuild. Pickle round-trip keeps warm graph reload sub-second.
  End-to-end: 421s full build → <60s incremental on a typical slice.
- **Python import resolver optimization (phase 47).** Symbol-table
  lookups are now batched and cached; cross-package resolution uses a
  pre-built lookup instead of linear scans.

### Changed

- **MCP tool surface.** 14 tools → 16 (new tools listed above). All
  non-`cypher` tools accept `scope`. Response formatting now partitions
  by repo when scope is null.
- **Dead code pass 1.** Alive classifiers now recognize React hook
  patterns (`useXxx` with hook-return shape), JSX-returning components,
  and TS/TSX framework decorators alongside the existing Python
  patterns. Flask blueprint routes are exempted (`@bp.route(...)`).
- **BFS confidence propagation.** Multi-hop impact traversals now carry
  cumulative confidence; results can be filtered by threshold.
- **Hybrid search.** BM25 + semantic search is now the default, with an
  LRU cache for recent queries and a `mode` parameter for BM25-only or
  semantic-only fallbacks.
- **Context query batching.** The `context` tool consolidates 11
  separate Cypher queries into 4 batched ones.
- **Graph explorer.** Frontend hooks and detail panel handle the new
  node kinds (Component / Hook / FeatureFlag / APICall) and new edge
  types (GATES / SAME_FLAG / CALLS_ENDPOINT / RENDERS / USES_HOOK).

### Removed

- `code_intel/config.py` — configuration is now entirely env-var driven
  (see README "Configuration" table). Defaults live at their point of
  use instead of a central module.

### Infrastructure

- **Dockerfile.** Multi-stage build with `builder` (CLI entrypoint) and
  `server` (MCP server on port 8765) targets. Dependencies are
  installed via a cached stub layer so source changes rebuild fast.
- **`.dockerignore`, `uv.lock`.** Added for reproducible builds.

### Dependencies

- Added: `tree-sitter-typescript` (TS / TSX grammar), `pyyaml` (pnpm
  workspace parsing).
- Removed: nothing.

## v1 — Initial open-source release (2026-03)

- Structural pipeline with 12 stages (Python only)
- Intent capture layer: commits → PRs → Linear → Notion
- 14-tool MCP server
- React + sigma.js graph explorer
- Self-healing GitHub Actions workflow (`rebuild-graph.yml`)
- Feature documentation synthesis via Claude API
