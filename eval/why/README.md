# `why` benchmark: the cited history against `git log -L`

Does `code-intel why SYMBOL` give the commits that really shaped a symbol? Are its PR numbers and issue references
right? How long does a call take? The bars were written down before the first measurement and were not moved
after it.

## Setup

- Repositories: pallets/click @874ca2b (2,291 commits) and Textualize/rich @43d3b04 (4,152 commits). Each has a
  graph built at that commit and its full history.
- Sample: 100 Function, Method or Class nodes per repo, each with at least 3 lines and outside tests, drawn with
  seed 11. `oracle.py` saves the sample on its first run and reuses it.
- Oracle O(s): `git log -L <start>,<end>:<path> HEAD` with no timeout, the exact commits that changed the
  symbol's lines.

```bash
python eval/why/oracle.py click/.code-intel/graph.db click/.git 100 11 why_click.json
python eval/why/latency.py click/.code-intel/graph.db click/.git why_click.sample.json why_click_latency.json
python eval/why/github_prs.py click/.code-intel/graph.db click/.git pallets/click why_click.json 25 11 why_click_prs.json
```

`github_prs.py` is the only step that uses the network. It calls GitHub's public `commits/<sha>/pulls` endpoint
without a token, for an independent check of the PR numbers. It caches the responses, so a rerun makes no new
requests.

## Bars (pre-registered) and results

| # | Metric | Bar | click | rich |
|---|--------|-----|-------|------|
| M1 | Answers from the full history at the default 5 s timeout | ≥ 95% | 100% | 100% |
| M2 | Cited commits that are in O | ≥ 0.98 | 0.998 | 0.995 |
| M3 | Blame alone (the fallback): share of O found, macro mean | ≥ 0.50 | 0.75 | 0.82 |
| M3b | Blame alone: its oldest commit is O's oldest | ≥ 60% | 72% | 79% |
| M4 | Listed commits ∩ O over min(8, \|O\|) | ≥ 0.95 | 0.70, a miss | 0.98 |
| M5 | PR numbers attached that GitHub lists for the commit (25 sampled commits per repo) | ≥ 0.95 | 13/13 | 17/17 |
| M5b | Commits GitHub links to a merged PR where `why` attached that PR | ≥ 0.80 | 13/14 | 17/17 |
| M6 | Parsed issue / ticket references that are real references (hand-checked) | ≥ 0.95 | 31/31 | 5/5 |
| M7 | Latency per call, p50 / p95 | ≤ 400 ms / ≤ 2 s | 174 / 339 ms | 148 / 244 ms |
| M8 | Answers within 1,500 tokens | 100% | 100% (max 709) | 100% (max 405) |

- **M4 misses on click.** The cause is a design choice: mechanical commits (formatters, typing passes; 23% of
  click's commits on these symbols) are folded into one line, and the metric counts them as not listed. Counting
  only substantive commits, recall@8 is 1.000 on both repos.
- **M2:** the commits outside O come from `git blame`, which tracks lines with a different algorithm than
  `git log -L`.
- **M5b:** the miss is a commit merged without a merge commit or a `(#N)` subject.
- **M7** is measured at normal priority, on a machine with a 1-minute load of 19-30. Run at background priority
  (efficiency cores), the same calls take p50 1.06 s on click.
- **Not measured yet:** django (33,000 commits, Trac-ticket references).
