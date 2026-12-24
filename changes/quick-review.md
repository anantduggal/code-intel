Added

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
