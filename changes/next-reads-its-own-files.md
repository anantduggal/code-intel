Changed

- **A Next.js project's graph is updated faster.** Each build and each update parsed every TypeScript file once more to see what it exports,
  though only pages, routes and modules of server actions matter to Next.js. Now only those are read.
