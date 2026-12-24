Fixed

- **An agent window keeps code-intel when its old server dies right after an upgrade.** The window looked for the new program only when the next question came: a
  server that died before that took the connection with it. Now the installed version is looked at once more, also in the middle of an installation, and
  a new one gets the questions that were open.
