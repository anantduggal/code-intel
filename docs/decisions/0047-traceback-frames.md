# 0047. A pasted traceback links its frames exactly, innermost first

**Status:** Proposed (`50d711b`, on a branch not yet merged).
Extends [0046](0046-issue-length-queries.md).

## Context

Issue-length search links the names an issue mentions to their definitions ([0046](0046-issue-length-queries.md)).
A traceback is a list of names too, and the linker read it as one: by name alone, in print order, capped at 10
links. Two things went wrong on real reports.

- **Worst first.** Print order is outermost first. A Django management-command traceback starts with
  `execute_from_command_line` and `run_from_argv`, which filled the links before the frame that raised.
- **Generic names.** A frame's function is often `handle`, `run` or `__call__`. By name alone such a name links a
  namesake in another file, or nothing at all, because it names too many definitions.

A frame is more precise than that: it gives the file and the line. In SWE-bench Lite's Django tasks, 18 of 102
issues paste traceback frames (15 a whole traceback, 3 a few frames without its header), and three of them missed the gold function at func@10 only because of the two problems
above.

## Decision

`search/entities.py` reads the frames before it reads any other name:

- `traceback_frames()` parses CPython frames (`File "…", line N, in f`) and pytest frames (`path.py:N: in f`), and
  returns them innermost first.
- A frame's path is matched to a repo file by suffix, so `site-packages/` and absolute prefixes drop off. A frame
  outside the repo links nothing.
- The frame links the definition of that name in that file. When there are several, it links the one whose lines
  span the frame's line.
- Frame lines are removed from the text before names are linked, so the same names are not linked a second time,
  loosely.

The `link_traceback` field turns it off (`search/engine.py`).

## Alternatives

Each one was measured on the same 102 tasks, and each was dropped:

- **A generic name, qualified by a linked class** (`handle` -> `Command.handle` when `Command` is linked):
  func@10 1 won, 2 lost.
- **Every member of a small linked class** as one more list: 0 won, 2 lost.
- **The methods of the classes among the top results**, as one more list: func@10 4 won, 2 lost, but func@5
  2 won, 3 lost. It trades the top of the list for the bottom.
- **Frame order without file matching**: the generic-name problem remains.

## Evidence

SWE-bench Lite's Django tasks, as LocAgent filters them (`czlll/SWE-bench_Lite`, 102 tasks), scored by LocAgent's
Acc@k over the functions the fix edits, with tests included. Rerun with the committed harness:

```
python eval/localization/run.py --tasks <czlll SWE-bench_Lite parquet> --ids <102 Django ids> --repos <clones> \
    --work <dir> --set link_traceback=false --out off.json
python eval/localization/run.py --tasks <...> --ids <...> --repos <...> --work <dir> --out on.json --baseline off.json
```

| n=102 | file@1 | file@5 | func@1 | func@5 | func@10 |
|---|---|---|---|---|---|
| traceback off | 47 | 74 | 25 | 50 | 55 |
| traceback on | 48 | 75 | 24 | 51 | 58 |
| on, the 36 issues that name no gold file or definition | 2 | 16 | 2 | 7 | 10 |

The last row is unchanged with traceback linking off: an issue without names has no frames to link. That stratum
holds 20 of the 27 file@5 misses, and is where the next ranking work goes.

- On the primary metrics, judged together (Holm, two-sided alpha 0.05), it is not a significant gain:
  - func@5: 50 -> 51 (2 won, 1 lost; exact sign test p = 1.0);
  - file@5: 74 -> 75 (1 won, 0 lost; p = 1.0).
- func@10 is 55 -> 58: 3 won, none lost, sign test p = 0.25. It is kept as a targeted fix that loses nothing, not
  claimed as a gain.
- Linking cost: a median of 0.42 ms per issue with frames, 0.61 ms without, over the 18 issues with frames
  (`EntityLinker.link`, each issue's median of 50 warm calls; an 18-core arm64 Mac, alone in a timing slot). Either way it is
  well under a millisecond, a negligible part of a search.

## Consequences

- A traceback in an issue now points at the frame that failed, not at the command-line entry point.
- Frames in vendored or installed copies of the repo's own code link to the repo file, because of the suffix match.
  A frame in a file of the same relative path that is not the repo's own would link wrongly. On the 18 Django issues
  with frames this never happened: of 238 frames, 181 linked, and none of them to a file outside the repo's own
  package. 45 of those links are to a function whose lines at the base commit do not hold the frame's line: the trace
  came from another version of the file, and the frame still names that function.
- `traceback_frames()` knows two formats. Other languages' traces are read as ordinary names, as before.
