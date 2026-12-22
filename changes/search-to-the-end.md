Fixed
- **`tests-for` and `trace` search to the end.** Where one step of the search reached more than 20,000 symbols,
  `tests-for` left the rest out without a word; `trace` did at 5,000 and said so. Neither cuts any more. Among very many
  paths `trace` could say that there is none; the best one is now always found. Only the list of further paths still
  stops, after 50,000 partial ones, and says so.
