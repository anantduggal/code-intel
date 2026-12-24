Fixed

- **What a project sets and nobody can read is no longer taken for the default, in Vue, Svelte, SvelteKit and Nuxt.** `ref<Shop | Cart>(new Shop())` and `writable<any>(...)`
  have the type that is written, not surely that of the first value, and in JavaScript a `ref` or a store may hold something else later. `$basket` of a store made by hand is what it
  holds, not the store. Where `srcDir`, `kit.files` or an `alias` comes from the environment or another file, `~/shop` leads nowhere instead of to the default folder;
  `resolve(__dirname, "src")` and constants of the file are read now. In a layer of Nuxt, `~` is the layer's own folder. Existing graphs are rebuilt once.
