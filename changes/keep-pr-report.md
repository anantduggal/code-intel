Fixed

- `code-intel pr --post` keeps the finished report in the job summary and `--output` file when GitHub cannot return the previous report.
  The job now reports connection failures and HTTP rate limits without repeating a write whose reply was lost.
