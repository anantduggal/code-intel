Fixed

- TypeScript dead-code analysis and caller lookup follow the current symbols in a file’s resolved imports. Incremental updates can change a default export from a function to a component or back without misreporting an imported symbol as unused.
