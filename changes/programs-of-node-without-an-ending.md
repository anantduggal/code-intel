Added

- **A JavaScript or TypeScript program without a file ending is in the graph.** A command such as `bin/www` that begins with `#!/usr/bin/env node` was left out: nobody
  called what it calls, and a review that saw a function removed did not say that the command still uses it. Its first line now says how it is read, with `node`, `deno`,
  `bun`, `tsx`, `ts-node` or `zx`, also behind `npx`, `npm exec`, `pnpm exec`, `yarn` or `bunx`. Existing graphs are rebuilt once.
