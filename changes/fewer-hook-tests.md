Changed

- **Fewer tests for the hook that gives an agent its context, one for each behaviour, and none that goes by the clock.** 74 cases are 42
  now. New among them: a word of the language such as `None` is never looked up, `rm` with a name behind it gets no context, and the graph,
  its age and its search index are all read from the published build. The Grep hook takes `--wait SECONDS`, how long it may wait for an update;
  `setup` leaves it out and the hook waits up to 8 seconds as before.
