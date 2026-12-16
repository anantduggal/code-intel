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

These numbers come from an external harness that is not in this repository yet. It uses public inputs: LocAgent's
filtered SWE-bench Lite (`czlll/SWE-bench_Lite`, 102 Django tasks) and a 5,000-resample paired bootstrap. A second,
independent run reproduced every rank. n=102:

| | file@1 | file@5 | func@10 |
|---|---|---|---|
| before | 0.26 | 0.51 | 0.28 |
| BM25 over whole files | 0.33 | 0.64 | - |
| BM25 over function bodies | 0.26 | 0.53 | 0.37 |
| now | 0.46 | 0.72 | 0.54 |

Paired against the better baseline:
- file@5: +0.09 [+0.01, +0.17];
- func@10: +0.17 [+0.09, +0.25].

The 98 tasks outside the harness's design set give 0.72 and 0.55. The usual retrieval suite (names, literal text,
concepts, scoped and nonsense queries) is unchanged.

The added work costs about 0.4 ms per issue query. The same change made long queries faster: each distinct word is
scored once, and the literal scan skips files that can't contain the text. The warm p50 for a Django issue fell
from 23 to 9 ms, with identical scores. Details and alternatives:
[decision 0046](decisions/0046-issue-length-queries.md).

## Turning parts off

These are `SearchEngine` fields with module defaults in `search/engine.py`:
- `entity_mode` (`"rrf"`, `"pin"`, `"off"`);
- `expand_members`;
- `neighbours` (None disables it);
- `long_query_words` (20) and `long_meta_weight` (0.0);
- `long_test_penalty` (0.0 lists tests last; 1.0 ranks them as usual).
