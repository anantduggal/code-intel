Fixed

- **In a fresh clone of a SvelteKit or Nuxt project, `$lib/shop` and `~/shop` lead to the file.** Both frameworks write what these names stand for into a
  tsconfig that is not in git, so before the first start of the project such an import led nowhere, and what it calls was reported as dead. The rules of
  the two are known now: `kit.files.lib` and `kit.alias`, `srcDir` and `alias`, and the layouts of Nuxt 3 and 4. Existing graphs are rebuilt once.
