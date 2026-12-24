Fixed

- **Python: a name under a decorator is what the decorator makes of it.** After `@command() def cli(): ...` in click's own code and tests,
  `cli.make_context()`, `@cli.command()` and `cli.add_command()` had no link, so "who calls `Command.make_context`?" left them out. Now the
  type that the decorator is declared to give back is read as it is written: `Command | Callable[[F], Command | CmdType]`, the class handed
  over in `@command(cls=Group)`, and through decorators that give back what they get (`@option(...)` above `@command()`). It helps every
  project that writes such a decorator. Existing graphs are rebuilt once.
