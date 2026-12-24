Fixed

- **A build or a review of a TypeScript project with Apache licence headers no longer parses every file in search of Express routes.** A file counted as soon as
  its text contained "express", as "either express or implied" does. Now it counts when it imports one of the packages, or reads a type such as `Router`,
  wherever that comes from. Routes in files that import the package by a path, as the examples of koa-router do, are found, too.
