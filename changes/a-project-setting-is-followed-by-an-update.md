Changed

- **An edit of `package.json`, `tsconfig.json` or `pnpm-workspace.yaml` no longer builds the whole graph.** An update looks up
  where each TypeScript and JavaScript import leads by the new settings, and reads only the files again of which an import leads
  elsewhere, and those that import them. A new version or a new dependency from outside moves none. Reviews do the same.
  - Your next build builds the graph once in full.
