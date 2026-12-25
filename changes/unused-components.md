Added

- **`code-intel dead` answers for React components and hooks, and calls nothing dead that only a framework loads.** A component or a hook that nobody
  renders, imports or calls is listed with its line, and one that only an unused one renders is "unreachable", as with functions. A tag, `lazy`, `dynamic`,
  `memo`, `as={Card}`, a story of Storybook and an import in an `.mdx` or `.astro` page (or a `.md` page of Docusaurus) are uses; `Card.displayName = "Card"`
  is none. `--kind component` and `--kind hook` ask for them alone. A page, a route module or an endpoint that a framework loads by its place was told dead:
  `load` of SvelteKit, `GET` of Astro, `loader` of React Router, `Layout` in `app/root.tsx`, a composable that Nuxt imports by itself. What a file exports
  that no code imports, or whose default export nobody takes, is possibly dead now, not confirmed, and so is what only a page of Vue, Svelte, Astro, MDX or
  HTML names. The answer names the files whose code no other TypeScript, JavaScript, Vue or Svelte file imports, tests aside, one row a file: a forgotten
  file stands there, and such a route.
