# Graph explorer

A drawing of the project in the browser: what it is made of, what hangs on what, and what breaks if you change something.

```bash
code-intel build --repo .
code-intel explore
```

`explore` serves the graph on localhost and opens `http://localhost:8765/explorer/`. `code-intel explore --changes main...HEAD` shows
in red what that diff changes and what it can break.

`code-intel serve` serves the same page at `/explorer/`, next to the MCP endpoint.

The explorer reads the graph through a read-only bridge with the same functions that answer an agent, so both get the same
answers. It adds nothing to build time or to the MCP tools.

## How to read it

Each row is a part of the project. The rows stand in an order: what uses others at the top, what is used by others at the bottom.
A line runs from a part down to each part that it uses, thicker for more links. A line on the left leads back up: mostly the two use
each other, directly or around a corner.

Red is the answer to one question, at first "what can break?" for the function that is called most from other files. The red piece of
a bar is the share of that part that can break, the names on the right are the first of them, and the red lines lead to the change.

What is red is sure. Where the graph is not (a call that an override may take, a request that may reach one of three routes), the
page says "may", counts it apart and leaves it black: "12 can break; 3 more may". The line between the two is that of the `impact`
tool (confidence 0.7). Where no user was found, the page says that and, as `impact` does, which calls no graph sees.

The rows are functions and classes with their code while there are a few, functions and classes by name up to 17, else files, else
folders: the largest are opened as long as 17 rows are enough, and folders with less than 1 % of the code share a row. If files
leave rows free, their functions take them: from the largest file first, the most used ones and those that use the most. The row of
the file, "275 more in agent.py", opens to the others. An opened part has at most 300 rows; the others stand together in one, "250
more", which opens to them. A file without a function is a row, too, if something hangs on it: a script, or a list of constants.
Tests are not drawn among the code; the line below the drawing opens them. A graph without a function or class says what the
build looked at and why nothing came of it.

## What you can do

- **Open a part.** Click its name: a folder shows its files and folders, a file its functions and classes. The red keeps answering
  the same question there, so the number in the row is the number of the page. The names above the title lead back.
- **Open a function or class.** What uses it stands above it, with the line of code that does and the numbers of all of them if
  there are several, and what it uses below. The page also shows its docstring, how many can break when it changes, how many test
  files reach it, whether the build found it unused, what it and its file take from outside the project, what its file often
  changes together with, the processes it is a step of, the methods of a class, and the way to its file and its group. "Copy its id"
  takes the name that every tool and command understands. "Show where in the project" (`i`)
  draws in the whole project what can break. Code that stands outside of functions, such as the `main()` at the end of a script,
  is a user, too: it is shown as its file.
- **Open a route, a field, a constant or a package.** Search for `/members`, `Till.total`, `router`, `MAX_SIZE` or `requests`. A route stands
  between the functions that send a request to it, each with its line, and its handler. Above a field, and a variable
  at the top of a Python file, stands who reads it and who sets it, each time with the line and with what is written there. Above a constant stands who refers to it in Python, Go,
  TypeScript and JavaScript; in Python, and above a package variable of Go, who sets it, too. For TypeScript and JavaScript the build records no
  packages from outside.
- **Changes** (`c`): what a diff changes and what that can break, your uncommitted work or any ref that `diff_impact` takes
  (`HEAD~1`, `main...HEAD`). It is the `diff_impact` tool's answer, drawn.
- **Dead code** (`d`): the answer of `code-intel dead` with its three grades: what nothing uses, what only dead code uses, and, apart from
  the red, what is perhaps unused. Each with the evidence of the build.
- **Path** (`p`): how one function reaches another, the `trace` tool's ranked paths, shortest first. Along calls only, or along every
  link. With no path, the page says so and draws the one that leads the other way, if there is one.
- **Show all by name** lists everything that is marked, with file, line and reason, 2,000 on a page; so does the number behind the
  names of a row.
- **Folders or groups.** Groups are the communities that the build finds: what calls each other, wherever it lies.
- **Only functions, classes or types; only calls.** The words under the first sentence.
- **Search.** `/` or Cmd/Ctrl+K. It finds functions through the server's search engine (exact names first), constants, routes, files,
  folders and packages from outside the project, and after these up to four fields of classes and structs. A field whose whole name you
  type, `Till.total`, stands first. Fields are known in Go, Python, TypeScript and JavaScript
  projects.
- **Links.** The address holds what you are looking at, so a link opens the same thing, and Back goes back:
  - `#/?in=src/shop/`: a folder, or a file.
  - `#/?at=src/shop/cart.py:Cart.pay:Method`: a function or class.
  - `#/?break=<id>`: what can break when that one changes, in the whole project.
  - `#/?changes=main...HEAD`: a diff. `changes=` alone means uncommitted work.
  - `#/?dead`: the dead code.
  - `#/?path=<from>&to=<to>`: a path. Names work as well as ids, as in `trace`. Add `&edges=all` to follow every link.

  Links of the first explorer (`#/community/<id>?node=<id>`) still open their group, function or route. What a link names and the
  graph no longer holds is said at the top of the page, and the rest of the link still counts. `code-intel explore` takes the
  questions, too: `--changes [REF]`, `--dead`, or `--path FROM TO`.

## How it reads the graph

- The page sends `tools/call` requests to `POST /api/mcp`. One of them, `drawing`, gives a whole page: the choice of rows and their
  order need every definition and link at once. The server reads them once for each build and keeps them.
- What can break is the `impact` tool's answer followed to the end, changes are `diff_impact`'s and paths are `trace`'s. The rows, "use
  it" and "directly" come from that one answer. One thing is left out: a file that imports something only for a function in it, because
  that function stands there itself. If the file runs that function when it is started, it stands one step behind it.
- No graph data leaves the machine, and nothing is fetched from third parties.
- On code-intel's own graph (22,000 nodes, 86,000 links) the first view stands 0.8 s after somebody opens the page of a server that has
  just started, and a later one after 0.3 s; umami (7,400 nodes): 0.5 and 0.3 s. The first explorer needed 1.8 and 1.0 s, and 1.1 and
  1.1 s, on the same server (medians of 5, in turns, one Mac with other work on it, headless Chrome). A part of each view is the
  server's look at whether files have changed. A diff of 28 files takes about 3 s to read; its other pages come at once until the diff
  changes. `npm run replay -- <graph.db>` in `code_intel/explorer/frontend` times the page's questions without a
  browser.

Why one drawing in place of the 3D map: [decision 0167](decisions/0167-the-explorer-is-one-drawing-that-answers-three-questions.md).

## Building the frontend

The built page is committed in `code_intel/explorer/static/`, so a pip or uv install needs no Node. To change the
page (source in `code_intel/explorer/frontend/`: Vite, React and one style sheet):

```bash
cd code_intel/explorer/frontend
npm ci
npm run dev
```

- `npm run dev` reloads while you edit, and passes `/api/mcp` on to a `code-intel serve` on `localhost:8765`.
- `npm test` runs the unit tests of the pure logic (`node --test`).
- `npm run build` checks the types, then rewrites `../static`.

Commit the rewritten `static/` with the source. A pull request that changes either of them runs the tests and builds the page again,
and fails where the committed page is not what its source builds. `code_intel/tests/test_explorer_in_a_browser.py` opens the page in
Chrome without a window, clicks through it and looks that nothing sticks out at four widths.
