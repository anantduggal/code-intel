Fixed

- **An agent window that is open goes on with the new code-intel after an upgrade**, on macOS and Linux. Until now its server kept the old program: each
  question was answered with "The graph ... cannot be loaded", or took longer, or knew nothing of what the upgrade brought, until `/mcp` or a new window.
  The process that the client starts now keeps only the connection, and starts the new server behind it. A window that is open while this version is installed
  still needs `/mcp` once.
