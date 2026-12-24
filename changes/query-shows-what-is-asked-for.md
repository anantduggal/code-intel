Fixed

- **`query` shows the ranks and the processes of its results wherever they are asked for.** With `include=["all"]` the place in the
  list and the rank in each index were missing beside the snippets. With `["process_groups"]` the processes were missing as soon as
  the results lay in a backend and a `frontend/` folder; they are sections within each now, and a line says so when no result
  belongs to one. "Results are grouped by process" stood above plain lists, too, and now only stands where they are grouped. A
  result's number is its place in the whole list everywhere.
