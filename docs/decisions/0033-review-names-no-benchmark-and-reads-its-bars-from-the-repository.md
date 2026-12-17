# 0033. The review names no benchmark, and reads its bars from the repository under review

**Status:** Accepted (`16a153e`, `e240f50`, `ad0e967`, `88020f0`). Applies to `code_intel/review/**`,
`code_intel/skills/review/**` and the review prompts.

## Context

An audit of the review's product text found two choices taken from an evaluation repository:
- **The override-drift note.** A renamed override whose base hook was renamed too is a note, not a warning. The
  comment justified it with a calibration "on click's last 30 merged commits". That window holds 9 commits of the
  review's evaluation sets, development and test alike.
- **The hub floor.** A hub needed `max(5, p90 fan-in)` callers, and 5 was click's p90. It was a fixed bar taken from
  the evaluation repository and applied to every repository.

Comments and docstrings also cited measurements on click and rich (rich is in a held-out set). A product that names
its benchmark, or carries a bar tuned on it, can look better there than anywhere else, and the scores stop meaning
what they claim.

## Decision

- **Reasons, not calibration, for the override note.** When the base hierarchy renamed the hook too, the override
  still overrides under its new name, so calls through the base type reach it as before. No override was lost, so it
  is a note. The decision stands on that reason alone; the behaviour is unchanged.
- **The hub bar comes from the repository under review.** A hub's fan-in is at least the repository's p90 fan-in
  over the functions that have a caller, and at least 2 (`HUB_FLOOR` in `checks.py`: one caller is no hub). The bar
  moves with the repository; no constant comes from another one.
- **No benchmark words in product text.** `code_intel/tests/test_review_no_benchmark_words.py` scans comments,
  docstrings, string literals and prompt files (not code, so a library may still be imported). It fails on an
  evaluation repository's name or slug, a common-word repository named as one ("rich's", "on requests"), an item id, a
  benchmark word, or a calibration claim tied to a set. Measurements live here and in `eval/`.

## Alternatives

- **Recalibrate the override note on other repositories.** It would keep a measured rule where a reason suffices,
  and it would need a fresh, held-out window for each recalibration.
- **Keep a fixed hub floor chosen on non-evaluation repositories.** Any fixed number is right for one size of
  repository and wrong for the others; the floor of 2 is a definition (one caller is no hub), not a tuned bar.
- **Also require twice the median fan-in.** In a small repository the median of the called functions is close to
  their p90: with one function called from five modules, the bar would be 10 and its only hub would not count. On the
  three repositories below the median term never set the bar.
- **A word list in review instead of a test.** A test fails the build at once and names the line.

## Evidence

Hub bars before (`max(5, p90)`) and after (`max(2, p90)`), over the functions that have a caller, at
each repository's HEAD (`Index.of(SnapshotBuilder(repo).at("HEAD"))`, `Index.hub_threshold`):

| Repository | functions with a caller | p90 | median | bar before → after | hubs before → after |
|---|---|---|---|---|---|
| click | 432 | 6 | 1 | 6 → 6 | 46 → 46 |
| typer | 438 | 4 | 1 | 5 → 4 | 33 → 49 |
| code-intel | 3,937 | 5 | 1 | 5 → 5 | 479 → 479 |

The guard flags every line of the audit on main before this change (`checks.py` lines 44, 182, 529-531 and
1063-1066, `describe.py` 268, and three "benchmark" docstrings) and passes after it.

## Consequences

- On repositories whose p90 fan-in is below 5, more functions count as hubs: their untested-hub notes and hub flags
  appear where they did not. They are notes; no severity changed.
- Any later change to the test selection or the hub notes is measured outside the evaluation repositories.
- A new comment that names an evaluation repository fails the build; its numbers go into a record here.
