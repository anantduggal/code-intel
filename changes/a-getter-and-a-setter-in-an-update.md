Fixed

- **An edit of a TypeScript file that uses a class with a getter and a setter of one name is an update again.** Since both are symbols of
  their own, each such edit built the whole project anew. The answers were right, but they took as long as a first build.
