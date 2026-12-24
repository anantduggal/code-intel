Fixed

- **Go: who depends on a method no longer lists the places that hand another type over.** `write(YAML{})`, where `write` takes a `Render`, was listed for
  `JSON.Render` and every other type that fits, though only a `YAML` can be in there. `impact`, `callers` and `trace` name it now for `YAML.Render`,
  and for the interface's own method, whose shape the place needs. A value that comes as an interface still leads to each type that fits.
