# Searching with an issue or a long question

`search` takes any text. A name (`OrderService.place`), a phrase from the code (`"quantity must be positive"`)
and a short description ("apply a discount code") each have their own path. A pasted bug report, a traceback, or
a question of a few sentences gets the treatment below, so that the code to change comes first.

## What happens

- **Names in the text are linked.** `QuerySet.delete()`, `django.db.models.deletion.Collector`, `ModelAdmin`,
  `get_queryset`, `forms/models.py`: each identifier-shaped name, dotted path or `.py` path is looked up on its
  own. A name counts only when it names 1–3 non-test definitions spelled exactly that way, so `Model` or `save`
  are never linked. A dotted path that is a module (`django.db.models.deletion`) links its file. The
  linked definitions are fused into the ranking as one more list (`search/entities.py`).
- **Traceback frames first, exactly.** A pasted Python traceback (`File ".../django/db/models/query.py", line 12, in
  filter`, or pytest's `django/db/models/query.py:12: in filter`) names a function in a file at each frame. Each frame
  links the function of that name in that file, the one spanning the frame's line first, innermost frame first: the
  frame that failed is usually the code to change. Frames outside the repository link nothing. The frames are then
  taken out of the text, so their names are not linked again by name alone, where the outer frames
  (`execute_from_command_line`, `run_from_argv`) used up the links and a frame's `handle` linked a namesake elsewhere.
- **Then their neighbours.** The methods of a linked class, the definitions of a linked file, and the callers and
  callees of a linked function are each fused as one more list. Each list keeps the order of the body ranking. The
  callers and callees come from `neighbours.npz`, which the build writes next to the search indexes.
- **At 20 words or more, bodies decide.** The metadata list (name, signature, docstring) is left out, and the
  ranking uses the body records (file, class, signature, callers and callees, source). Short metadata records
  match a few of a long text's many words too easily.
- **Tests come last at that length.** Test code is still listed, after the code under test.
- **A pasted line of code is still a literal match.** When the text occurs verbatim in the source, none of the
  above is added, and the literal hit stays first.

Results show why each one is there: `entity`, `members` and `neighbours` appear in a result's sources next to
`body`, `meta`, `literal` and `exact`.

## Evidence

SWE-bench Lite localization on Django. The query is the issue text; the gold is the functions the fix edits; the
metric is LocAgent's Acc@k. Search runs at its defaults, with tests included.

Measured with `eval/localization/run.py` on public inputs: LocAgent's filtered SWE-bench Lite
(`czlll/SWE-bench_Lite`; its 102 `django/django` rows, listed in `eval/localization/django_102.txt`), every arm on the
same indexes. n=102:

| | file@1 | file@5 | func@10 |
|---|---|---|---|
| issue-length features off | 0.30 | 0.60 | 0.37 |
| issue-length search ([decision 0046](decisions/0046-issue-length-queries.md)) | 0.46 | 0.73 | 0.54 |
| and traceback frames ([decision 0047](decisions/0047-traceback-frames.md)), the default | 0.47 | 0.74 | 0.57 |

Command, for the middle row (47, 74 and 55 of 102). The first row adds
`--set long_query_words=1000000 --set entity_mode=off`; the last drops `--set link_traceback=false`:

```
python eval/localization/run.py --tasks <czlll SWE-bench_Lite parquet> --ids eval/localization/django_102.txt \
    --repos <clones> --work <dir> --set link_traceback=false --out this.json --baseline off.json
```

Issue-length search against its features off (bootstrap, 5,000 resamples, seed 7): file@5 +0.13 [+0.06, +0.21]
(15 tasks won, 2 lost) and func@10 +0.17 [+0.09, +0.25] (20 won, 3 lost). With func@5 (+0.23, 24 won, 1 lost) it
is significant on the primary metrics (Holm, p = 0.0008). The usual retrieval suite (names, literal text,
concepts, scoped and nonsense queries) is unchanged: `python eval/retrieval/run.py --retriever engine`.

Linking traceback frames came later, measured with `eval/localization/run.py` on the same 102 tasks: func@10 55 → 58
(3 tasks won, none lost), file@5 74 → 75, func@5 50 → 51 (2 won, 1 lost), file@1 47 → 48, func@1 25 → 24. Only 18
of the issues paste traceback frames, so this is a change that loses nothing rather than a significant gain (exact
sign test, p = 0.25 at func@10). Details: [decision 0047](decisions/0047-traceback-frames.md).

The added work costs about 0.4 ms per issue query. The same change made long queries faster: each distinct word is
scored once, and the literal scan skips files that can't contain the text. The warm p50 for a Django issue fell
from 23 to 9 ms in a one-off profile (20 tasks, one arm64 machine; no committed command), with identical scores, which
`code_intel/tests/test_search_fast_paths.py` checks bit for bit. Details and alternatives:
[decision 0046](decisions/0046-issue-length-queries.md).

## Turning parts off

These are `SearchEngine` fields with module defaults in `search/engine.py`:
- `entity_mode` (`"rrf"`, `"pin"`, `"off"`);
- `link_traceback` (True);
- `expand_members`;
- `neighbours` (None disables it);
- `long_query_words` (20) and `long_meta_weight` (0.0);
- `long_test_penalty` (0.0 lists tests last; 1.0 ranks them as usual).
