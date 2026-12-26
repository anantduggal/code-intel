Fixed

- `review` and `pr` call a line an error for a removed name only where the line means it. Before, another use of the same word in the same function
  could be called broken, such as `flag.FlagSet.Uint64` for a removed `Context.Uint64`. A line that only may use the name is a warning.
