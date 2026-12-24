Fixed

- **An edit no longer takes callers of overridden methods away.** A method that calls `super().invoke()` and `command.invoke()` has one
  stored link to `Command.invoke`. Where the first is surer, the link did not say that the second can run a subclass's `invoke`. So
  after any edit in the project the subclasses' methods lost this caller, until the next full build.
