Fixed

- **`code-intel dead` no longer calls the default export of a plug-in confirmed dead:** a file that code loads by a path
  with a computed part (``import(`./plugins/${name}.ts`)``, `require(path.join(__dirname, "plugins", name))`), by
  `import.meta.glob` or by `require.context` is used. Where nothing says which file a load means, a default export that
  nothing else uses is possibly dead, with the load in the reason.
