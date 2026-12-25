Fixed

- **An update knows the first override of a TypeScript method when it comes, or goes, in another file.** The method that is overridden is marked for it,
  and its file was not touched, so the mark kept a path that nothing has, or stayed when the override was gone, until the next whole build.
