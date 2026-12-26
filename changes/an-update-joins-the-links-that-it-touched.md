Changed

- **`code-intel build --incremental` no longer joins every link again.** Between two symbols the graph stores one link for all their calls. An update
  takes these links apart, to follow each call again, and joined all of them afterwards, also where nothing had changed: in cli/cli some 7,000 for any
  edit. Now a link whose calls say the same as before stays as it is. In 80 commits of four open projects (rich, hono, cli/cli, tokio) the graph after
  each update was that of a whole build, in every row.
