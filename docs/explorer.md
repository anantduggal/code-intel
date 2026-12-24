# Graph explorer

A 3D "galaxy" of the code graph in the browser.

```bash
code-intel build --repo .
code-intel explore        # serves the graph on localhost and opens http://localhost:8765/explorer/
code-intel explore --changes main...HEAD   # ...with that diff and its blast radius drawn
```

`code-intel serve` serves the same page at `/explorer/`, next to the MCP endpoint.

The explorer reads the graph through the read-only `/api/mcp` bridge (questions by name, plus the server's own search and
impact), so it sees exactly what an agent sees. It adds
nothing to build time or to the MCP tools.

## What you can do

- **Galaxy.** Every community with 3+ members is a star. Its size shows the member count, its hue the region (the
  repo, or the top directory in a one-repo graph). Lines are the calls, imports and type uses between communities.
  The browser lays the graph out with d3-force-3d, seeded from each id, so a view looks the same every time.
- **What is in no star.** The first view holds all of the graph. A function, method, class or type that is in no
  such community is drawn beside the stars with its name, its file and its calls, and the left panel lists it. Up to
  80 names and files fit; if there are more, their files are drawn with how many each holds, and if those do not fit either,
  folders (the largest are opened as long as there is room) or the largest files and "N more files". A click opens a folder or
  "N more files", a double click a file, down to the names. A small project has no star at all: then this is the whole view. A graph without any definition says what
  the build looked at and why nothing came of it.
- **Fly in, members bloom.** Click a star, or its row in the left panel, to fly to it. Its card opens and its top
  members bloom around it. Flying close to any star does the same; stars you leave are windowed out.
- **Drill into a community.** Double-click a star, or press "Drill into community". Members stream in pages, hubs
  first, coloured by degree: hubs burn blue-white, leaves glow ember-red. The left panel has a file tree, symbol
  search, and kind and edge-type filters.
- **Node detail.** Click a node. The right panel lists its callers, callees, imports, type uses and subclasses
  (click one to jump to it, even when it is outside the view), with the lines of the calls. It also shows the file and line, the docstring, the
  community and the dead-code status. Double-click a node to pull in its 1-hop neighbours.
- **Blast radius.** With a node selected, press `i` (or "Show blast radius"). Everything that may break if it
  changes lights up in the `impact` tool's own tiers: will break, likely affected, may need testing, plus what the
  node calls. Dependents that are off screen are pulled in on shells around it, one shell per depth, and the panel
  lists each tier.
- **Path.** Select a symbol and press `p` (or "Path from here" in its panel), then select another and press `p`
  again: the explorer draws how the first reaches the second, the `trace` tool's ranked paths, shortest first. The
  start glows green, the end pink, the symbols between amber, joined by their hops; in the galaxy each step sits by
  its community's star, so a path reads as the communities it crosses. "Any edge" follows imports, inheritance and
  type uses as well as calls; with no path, the panel says so and draws the reverse one when it exists.
- **Changes.** Press `c` (or "Changes" in the top bar) to see what a diff changes and what it may break: uncommitted
  work by default, or any ref `diff_impact` takes (`HEAD~1`, `main...HEAD`). Changed symbols light up white and the
  rest in the `impact` tiers. In the galaxy a star takes its most severe member, and the panel ranks the communities
  the diff touches. In a community, its changed and at-risk members are pulled in and listed, each with the changes
  that reach it and the lines where it calls them. It is the `diff_impact` tool's answer, drawn.
- **Dead code.** Press `d` (or "Dead code" in the top bar). In the galaxy, stars light up by the share of their
  members the build flagged as dead, and the side panel ranks the communities and lists by name what is in none of
  them. In a community, confirmed-dead
  (red) and possibly-dead (amber) members light up, flagged ones that are off screen are pulled in, and the panel
  lists each with the reason the build gave. It selects exactly what the `dead_code` tool reports.
- **Search.** Press `/` or Cmd/Ctrl+K for the header search. It resolves a name through the server's search engine
  (exact names first) and falls back to a plain name match when the graph has no search index. Arrow keys and Enter
  pick a hit, and the explorer jumps into its community with the hit selected.
- **Links.** The URL holds the view, the selection and the open overlay, so a link opens what you were looking at:
  - `#/community/<id>?node=<symbol id>`: a community, with a symbol selected.
  - `#/?changes=main...HEAD`: a diff's blast radius. `changes=` alone means uncommitted work.
  - `#/?dead`: the dead-code overlay.
  - `#/?path=<from>&to=<to>`: the paths from one symbol to another. Names work as well as ids, as in `trace`. Add
    `&edges=all` to follow dependency edges too; leave out `to` to start picking a path.

  Back and forward move between views and selections. Opening or closing an overlay updates the current entry
  without adding one, so Back still means "the previous place". `code-intel explore` takes the same overlays:
  `--changes [REF]`, `--dead`, or `--path FROM TO`.

## How it reads the graph

- The page sends `tools/call` requests to `POST /api/mcp`. Most name one of the questions in `code_intel/explorer/page.py`,
  such as `communities` or `members`, with its values. The page sends no query text.
- The search box uses the bridge's `query` branch: the same engine as the agent's `query` tool, 22-44 ms per
  search on django.
- The blast radius uses the bridge's `impact` branch, which runs the `impact` tool's own traversal and returns it
  as JSON (ranked, at most 2000 symbols, counts always complete): 110-200 ms for a hub on django.
- What stands beside the stars comes from the bridge's `outside_groups` branch, once for each build of the graph: the
  choice between names, files and folders needs all definitions at once.
- The dead-code overlay is one question for all flagged definitions, using the `dead_code` tool's own filter (Function /
  Class / Method nodes with a `dead_reason` and a dead, suspected or deprecated status), so its number and its list are one. With
  6,000 of them (a made-up project) the list over the whole graph stands after 1.3 s and that of one community after 0.5 s; with
  the 345 of umami or fewer the time is not felt (one Mac, headless Chrome).
- The path overlay uses the bridge's `trace` branch: the `trace` tool's own search and ranking, returned as JSON
  whether or not that opt-in MCP tool is enabled (it only reads).
- The changes overlay uses the bridge's `changes` branch. It runs `diff_impact`'s own pieces (the symbols the
  diff touches, one `impact` traversal per symbol whose code changed, and the
  code that still uses what the diff removed) and returns the lists, not only the counts. The panel shows them, and the
  notes on what of the diff they do not cover.
- No graph data leaves the machine, and the fonts are bundled: the page fetches nothing from third parties.
- On django 5.1 (50k nodes, 135k edges; two runs of the page's own data layer against the real app, which
  `npm run replay -- <graph.db>` in `code_intel/explorer/frontend` reproduces) the galaxy loads in 0.5-0.8 s. A community's first page takes 0.7-1.2 s, each further page
  0.2-0.3 s, and a node's detail panel 50-60 ms.

## Building the frontend

The built page is committed in `code_intel/explorer/static/`, so a pip or uv install needs no Node. To change the
page (source in `code_intel/explorer/frontend/`: Vite, React, react-three-fiber, Tailwind):

```bash
cd code_intel/explorer/frontend
npm ci
npm run dev      # hot reload; proxies /api/mcp to a `code-intel serve` on localhost:8765
npm test         # pure-logic unit tests (node --test)
npm run build    # type-checks, then rewrites ../static
```

Commit the rewritten `static/` with the source. A pull request that changes either of them runs the tests and builds the page again,
and fails where the committed page is not what its source builds.
