Changed

- **`impact` names the lines that ask for a route by its path, and for an event by its text.** `app.get("/orders/:id", (req, res) => …)` has no name
  that another line could say. The lines with `/orders/` in a request that is put together, on a page, in YAML or in the settings of a proxy are told
  now, and those with `emit("done")` for `socket.on("done", …)`. Anybody outside of the project can ask, too: the answer says that it is whole of
  the functions with a name, and no longer of an event. `impact --json` has the lines as `asked_by_text`, and `whole` can be true there beside
  them: it speaks of the functions with a name.
