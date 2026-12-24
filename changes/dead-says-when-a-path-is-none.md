Fixed

- **`code-intel dead PATH` says when the graph holds nothing there.** A mistyped path was answered with "0 confirmed, 0 possibly dead", as if
  all were well. Now it is an error with the nearest paths, in the terminal and for the agents' `dead_code` tool.
