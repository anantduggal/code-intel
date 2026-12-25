Fixed

- **Rust: a call inside a macro at the top of a file no longer ends the whole build.** `once!(SUM, Price(1).total())`, where two traits
  have a method `total`, stands in no function. Since the change that finds the method which Rust runs, its search asked for that
  function's own trait, and the project got no graph at all. The call has its link now, as one in a function has.
