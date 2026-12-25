Fixed

- **The MCP server always ends when its window sends it a signal.** A SIGINT, SIGTERM or SIGHUP that came at the very moment in which the process of the connection went back to waiting was noted and never
  handled: both processes stayed until the pipe was closed or another signal came.
