Added

- **Vue and Svelte components are part of the graph.** A `.vue` or `.svelte` file is a component, by the name of the file. What its scripts and its markup
  call, show and hand on has links, as in any TypeScript file: `@click="save(1)"`, `{{ total() }}`, `<item-row />`, `{#each load() as item}`, `use:tooltip`.
  So a function that only a component uses has a user, and a request of a component reaches its route. Existing graphs are rebuilt once.
