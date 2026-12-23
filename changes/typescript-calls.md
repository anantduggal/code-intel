Fixed
- **A TypeScript or JavaScript call leads to the function that runs.** Existing graphs are rebuilt once.
  - A call belongs to the function it stands in. A call in a helper inside `plain` was a call of `plain`; it is now
    `plain` to `plain.helper` to the target. Class fields that hold a function and the methods an interface declares are
    symbols too.
  - A call has a certain link only when its value can have one type. The types of callbacks' parameters, casts, object
    types written in place and second names of a function are followed, so more calls have a link. Where only the compiler
    can choose, as between overloads, the links are possible ones (0.5) and none is certain.
  - After `const api = make()`, `api.save()` was a call of `make`. It is a call of `make.save` now, and `make` has the
    callers that call it. `api` links to `make`, and who reads `api` to `api` (`REFERENCES`), so what a change of `make`
    reaches can still be followed.
  - An import is an import, not a call. A file that only imports a function was listed among its callers. Re-exports,
    `import()` and `require` link files.
  - Every tracked file is read, whatever its folder is called. A committed file in a folder such as `build`, `dist` or
    `__mocks__` was skipped. Minified files, declaration files and `node_modules` stay out.
  - `await load<User>(id)` has its link, and what it returns has its type.
  - An incremental build gives a TypeScript file the links a full build gives it. With `--frontend`, a changed file makes
    the update read every TypeScript file again, which costs time in a large repository.
