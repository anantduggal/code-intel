# 0167. The explorer is one drawing that answers three questions

**Status:** Accepted. Replaces the 3D layout and the stars of [0014](0014-explorer-reads-through-the-bridge.md); its
read-only bridge and the committed build stay.

## Context

The explorer drew the communities of the call graph as stars in space. Where a star stood meant nothing, a name was there only for
the largest or under the mouse, and a small project had no star at all. Somebody who opened it for the first time did not learn what
the project is made of, what hangs on what, or what a change would break.

## Decision

- **Rows with names, in an order that means something.** Users stand above what they use, in the order in which the fewest links lead
  back up. A line that does lead up is on the other side, so a circle is seen at once.
- **One drawing for every size.** Its rows are functions while they fit, else files, else folders. So it is never empty while the
  graph holds a definition, and every definition is reached by opening parts. Rows that files leave free go to the functions in
  them, the next one always from the file with the most that have no row yet: one large file beside small ones, two equal
  ones and five small ones show by name what they are made of, by one rule. A file keeps its own row: imports lead to it.
- **One red.** It shows the answer to one question: what can break (at first for the function called most from other files), what a diff touches, what
  nothing uses. The answers come from the tools' own functions (`impact`, `diff_impact`, `dead_code`, `trace`), never from the page.
- **Red is sure.** What the graph only thinks possible is counted apart, says "may" and is not red. A single number for both would
  be larger and would be wrong for each.
- **The server chooses the rows.** `code_intel/explorer/project.py` reads all definitions and links once for each build,
  `drawing.py` chooses rows and order, and the page gets a finished drawing. The page holds no query and no copy of a rule.
- **Nothing is cut without a way on.** A part with more than 300 rows ends with a row that opens to the next ones, the list of names
  has pages, and the counts are always of all.
- **No 3D.** The page is HTML text with lines behind it: it can be searched, copied, read aloud and tested, and it needs no graphics
  chip.

## Alternatives

- **Keep the stars and draw the rest beside them:** done first. It cured the empty page, but the places still meant nothing.
- **A matrix of parts:** exact for many links, but it has to be learned, and its column names stand on their side.
- **Lay the graph out in 2D by force:** the same cloud, flat.

## Evidence

- A project with one function, or with two that nothing else calls, had no star: the page was empty although the graph was not.
  `test_the_first_view_shows_what_the_graph_holds` opens such projects and larger ones in a browser.
- `test_every_place_leads_to_every_function` opens every part of a drawing and finds each definition there once.
- A sentence can be right by itself and deny the rows under it. While this was built, "2 use it" stood beside "5 directly", because the two
  numbers came from two tools. So the rows and both numbers come from one answer, and the tests compare them with each other.
- First view on code-intel's own graph and on umami's, before and after: see [how it reads the graph](../explorer.md#how-it-reads-the-graph).

## Consequences

- `three`, `d3-force-3d`, Tailwind and Radix are gone; the page's script went from 1,466 kB to about 250 kB.
- Community names are the only place where groups of calls are named; the page shows folders first and groups on request.
- An order with the fewest links leading up is searched, not proven, and only for up to 34 rows; more rows get a good one.
