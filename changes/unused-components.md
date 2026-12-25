Added

- **`code-intel dead` answers for React components and hooks, and calls no export dead because no code imports its file.** A component or a hook that nobody
  renders, imports or calls is listed with its line, and one that only an unused one renders is "unreachable", as with functions. A tag, `lazy`, `dynamic`,
  `memo`, `as={Card}`, a story of Storybook and an import in an `.mdx` or `.astro` page (or a `.md` page of Docusaurus) are uses; `Card.displayName = "Card"`
  is none. `--kind component` and `--kind hook` ask for them alone. A framework loads a route module or an endpoint by its place, and its exports were told dead:
  `load` of SvelteKit, `GET` of Astro, `loader` of React Router, a composable that Nuxt imports by itself. What a file exports that no import names, or
  whose default export no import takes, is possibly dead now, not confirmed, and so is what only a page of Vue, Svelte, Astro, MDX or HTML names. The
  answer has one row for each file whose code no import in another TypeScript, JavaScript, Vue or Svelte file names, tests aside: a forgotten file
  stands there, and such a route.
