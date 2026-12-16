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
| `S` | `code-intel setup --agents claude` run in the work dir: the `.mcp.json` it writes, and its rules block in `CLAUDE.md`. |
| `G` | A + the code-intel Grep hook (`code-intel setup --grep-hook --no-mcp`). No MCP server: the graph reaches the agent only as annotations on its own Grep results. |

Arm G answers "what if the agent never adopts a tool?" The agent greps as in A, and after each Grep a PostToolUse hook
adds three things: the symbol each hit is in, the callee the graph resolves at that line, and the resolved callers of
any identifier in the pattern. Its effect is G−A in the deltas table. The report's "Grep hook" section adds whether
the hook fired, its latency, and the context it added. Runs use `--include-hook-events`, and the hook logs each call
to `CODE_INTEL_HOOK_LOG`. A G run that greps but whose hook never fired is a harness error.
`grep_hook_bench.py --runs <batch>` replays a batch's real Grep calls through the hook, with no agent: latency per
call (interpreter start included) and what each call adds.

The setup effect is S−B (rules vs none) and S−C (rules in CLAUDE.md vs a steering note in the system prompt). The
report has its own section for both. The turn-1 delta S−B is the size of the rules block; about 0 means CLAUDE.md
was not loaded. Claude Code does not load a CLAUDE.md that sits under a folder shaped like a session scratchpad
(`claude/s/<digits>/scratchpad`), so keep `$TMPDIR` out of one.

`--ci-ref SRC@SHA` serves and builds with code-intel at another commit, in its own checkout and venv under the
cache. With the base `d5d1d2c` it gives the scoreboard's base column on the same harness; with another lane's sha it
measures that lane's change.

Each run is `claude -p --output-format stream-json --verbose --strict-mcp-config --mcp-config <json> --model <m>
--max-turns N`, started in a fresh temp directory that holds only a `git archive` export of the subject repo at the
task's pinned commit (no `.git`, no history, nothing from our folders). The graph copy and the MCP config live in a
separate temp directory. User settings, hooks, plugins and skills are not loaded (`--setting-sources project,local
--disable-slash-commands`; `--isolation none` turns this off if your auth needs a user-level `apiKeyHelper`).

How the MCP side is wired, and why:
- **Tool schemas are in the prompt from turn 1.** `--tools Read,Grep,Glob,Bash` leaves out ToolSearch, so Claude
  Code's tool search is off. The debug log says `Tool search disabled: ToolSearchTool is not available` and
  `0/0 deferred tools`. Arms B and P cost about +6.0k tokens per request.
- **`--tool-search`** adds ToolSearch, which is Claude Code's default. The 12 tools are then deferred
  (`0/12 deferred tools included`), and the model must load a schema before it can call that tool.
- **`python -P -m code_intel.mcp.server`.** The server starts in the subject checkout. Plain `-m` puts that cwd
  first on `sys.path`, so a subject's own `code_intel/` package is imported instead of the install under test.
  In full1 that crashed every B/C run on the code-intel subject; with optional packages installed, it would
  silently serve the wrong code.
- **Preflight.** Before a batch, each repo's server is started the way a run starts it, and must import the
  install under test and answer an MCP `initialize`.
- **A run whose server is not `connected`** is a harness error: dropped from the report, re-run on resume.
  `reparse.py` applies the same rule to older batches.
- **`sanity/*.yaml`.** These prompts force one named tool call: a code-intel tool (for arms B, C, P and S) or Grep
  (for arms A and G; the task's `arms:` field limits it to those). Run them with `--tasks 'eval/agent_ab/sanity/*.yaml'
  --arms B,C,P,S,G,A`, then `sanity_check.py <out>`. It requires:
  - every MCP-arm run reached code-intel with no error reply;
  - every G run had its Grep hook fire, with no error;
  - arm A, the control, shows no hook event.
- **The placebo answers in the real tools' output shape.** The real tools declare an `outputSchema`, so a reply
  without structured content is turned into an error by the MCP SDK. sanity1 caught this: every P call failed. P now
  returns `{"result": text}` like FastMCP.

## Tasks (`tasks/*.yaml`)
Public repos only, pinned in `fixtures.yaml`: pallets/click 8.1.8, Textualize/rich v13.9.4, code-intel `d5d1d2c` and
django/django 5.1.4.

Classes:
- `who-calls`: includes calls through `super()`, through `self`-dispatch from a base class, and on narrowed
  receivers. Common method names make grep noisy.
- `impact`: transitive callers to depth 2, graded F1@10.
- `localization`: behaviour implemented across 2+ files.
- `is-dead`: mixes symbols that really are dead with symbols the tool wrongly called dead, which labellers marked alive.
- `trace-flow`: 5-8 frames across 4+ files, for a stated scenario.
- `grep-enough`: controls.

Tiers:
- `easy`: the 5 smoke tasks; a ceiling in smoke1.
- `hard`: the tasks the delta is about.
- `control`: the grep-enough tasks.

Every task's truth is a set of `path:QualifiedName` items (`<module>` for module-level code). Truth never comes
from code-intel:
- `source: oracle`: a compiler oracle (a mutation that pyright must flag at every true call site);
- `source: labels`: the two-labeller set in `eval/labels/`;
- `source: hand`: hand-verified, with an evidence line (`path:line` + the code) per item.

Tools:
- `enclosing.py` maps evidence lines to enclosing symbols with Python's `ast`.
- `oracle_truth.py` is the pyright mutation oracle, with modes `calls`, `refs` and `impact --depth N`.
  - A frontier level is one pyright run, with one sentinel parameter per function.
  - By-name call sites the oracle missed are listed for review; adjudications go in `truth.method`.
- `check_tasks.py --root NAME=<export>` checks that every evidence line exists and quotes its code, and that it sits
  in the item it backs. It also checks that every item is a real def and has evidence, and that a localization
  question does not name its own answers.

## Scoring (`score.py`)
Set precision / recall / F1 between the agent's final JSON list and the truth.
- **Impact tasks** are graded at a fixed k: F1@10 over the agent's ranked list, as `f1`. Unranked set-F1 is kept
  as `f1_set`, because it shows false drops when a better answer is a longer list.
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
- `--batch-budget-usd` stops starting runs at a cost cap. Re-run the same command to resume.
- `reparse.py <batch>` re-scores a batch from its raw transcripts after a truth or parser fix.

`report.py` gives:
- a per-arm table: F1, precision, recall, tokens in/out, cost, turns, tool calls, wall time, adoption %;
- paired deltas `B-A`, `C-A`, `P-A`, averaged over seeds per task first, with bootstrap 95% CIs over tasks;
- F1 win/tie/loss counts;
- a tool-definition overhead table: the turn-1 prompt delta vs A, overhead per run, and tokens in net of overhead;
- per-tier and per-class breakdowns;
- code-intel tool use by name.
