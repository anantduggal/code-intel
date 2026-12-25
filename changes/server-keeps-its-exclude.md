Fixed

- **A server for other machines goes on leaving out what its graph leaves out.** With a change that you hide from git, a server that was
  started on a graph built with `--exclude` told the excluded files, too, once that graph had been updated three times beside it. Where
  a graph that was built with options is deleted meanwhile, with such a change or without one, the server says so and gives no answer until
  it is built again: it answered from a new graph, built without your options.
