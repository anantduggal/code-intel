Fixed

- **A review tells every problem that the model finds.** The question asked for ten at most, so a change with more real
  problems lost the others, and nothing said so. There is no such number any more; `--max-issues N` still sets one.
  With an API key, an answer may now be as long as the model can write; 8,000 tokens ended the review of a change with
  many problems.
