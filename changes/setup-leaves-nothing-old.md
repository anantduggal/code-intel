Fixed

- **After `code-intel setup` answers no longer end with "AGENTS.md changed since the graph was built".** You build the graph and run setup, as the
  README says, and from then on every answer said so, and told your agent to build again. Setup writes its rules into `AGENTS.md`, which the graph had
  read before. Now every form of setup ends by bringing the graph up to date, as long as an update takes: 3 to 15 seconds in four projects. While a
  build runs it leaves the graph alone and says so. An edit of your own to that file is still told. The rules that setup writes are also no longer
  taken for what your project is about, as they were in an `AGENTS.md` that held nothing else. Existing graphs are rebuilt once.
