Fixed

- **`code-intel dead` no longer calls the `proxy.ts` of a Next.js 16 app dead.** Next.js runs it for the requests that its `config`
  selects, as it ran `middleware.ts` before the file was renamed. A file that a Dockerfile copies to a place where Next.js looks
  (`COPY docker/proxy.ts ./src`) counts as standing there, and so do pages, layouts and routes that are copied in.
