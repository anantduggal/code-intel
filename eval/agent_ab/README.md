# Agent A/B: does a coding agent answer code questions better, cheaper or faster with code-intel?

Graph tools for coding agents rarely raise accuracy in published A/Bs. They save tokens and turns, and only when
the agent actually calls them. This harness measures that on code-intel: the same questions, the same model, with
and without the MCP server.

## Arms
| arm | tools |
|---|---|
| `A` | Read, Grep, Glob, read-only Bash. No MCP server; code-intel is not needed. |
| `B` | A + the code-intel MCP server (stdio), serving a graph prebuilt from the same commit. |
| `C` | B + a one-paragraph steering note in the system prompt (`run.py: STEERING_NOTE`): does adoption change? |
| `P` | A + a placebo server (`placebo_server.py`): the same name, instructions, tool names and schemas, empty replies. |

Each run is `claude -p --output-format stream-json --verbose --strict-mcp-config --mcp-config <json> --model <m>
--max-turns N`, started in a fresh temp directory that holds only a `git archive` export of the subject repo at the
task's pinned commit (no `.git`, no history, nothing from our folders). The graph copy and the MCP config live in a
separate temp directory. User settings, hooks, plugins and skills are not loaded (`--setting-sources project,local
--disable-slash-commands`; `--isolation none` turns this off if your auth needs a user-level `apiKeyHelper`).

## Tasks (`tasks/*.yaml`)
Public repos only, pinned in `fixtures.yaml` (pallets/click 8.1.8, Textualize/rich v13.9.4, code-intel `d5d1d2c`).
Classes: `who-calls`, `impact`, `localization`, `is-dead`, `trace-flow`, and `grep-enough` controls.

Every task's truth is a set of `path:QualifiedName` items (`<module>` for module-level code). Truth never comes
from code-intel:
- `source: oracle`: a compiler oracle (a mutation that pyright must flag at every true call site);
- `source: labels`: the two-labeller set in `eval/labels/`;
- `source: hand`: hand-verified, with an evidence line (`path:line` + the code) per item.

`enclosing.py` maps evidence lines to enclosing symbols with Python's `ast`.

## Scoring (`score.py`)
Set precision / recall / F1 between the agent's final JSON list and the truth.
- **Lenient** is the headline. Light normalisation: `::`, `()`, module prefixes, absolute or shortened paths. A bare
  method name counts when exactly one truth item in that file ends with it.
- **Strict** needs the exact qualified name.

## Run
```bash
uv sync --python 3.12 --frozen
.venv/bin/python eval/agent_ab/run.py --smoke --arms A,B --seeds 1 --model claude-sonnet-5-5 --jobs 5 --out runs/smoke1
.venv/bin/python eval/agent_ab/report.py runs/smoke1          # writes runs/smoke1/report.md + report.json
```
- `run.py` clones and exports each fixture once, and builds one graph per (subject sha, code-intel sha) under
  `--cache`.
- It appends one row per run to `results.jsonl` and saves raw transcripts under `raw/`.
- It is resumable; `--dry-run` prints the commands.

`report.py` gives:
- a per-arm table: F1, precision, recall, tokens in/out, cost, turns, tool calls, wall time, adoption %;
- paired deltas `B-A`, `C-A`, `P-A`, averaged over seeds per task first, with bootstrap 95% CIs over tasks;
- F1 win/tie/loss counts;
- a per-class breakdown;
- code-intel tool use by name.
