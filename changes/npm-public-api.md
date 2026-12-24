Fixed

- **TypeScript and JavaScript: what an npm package gives its users is not called dead.** A method of an exported class that nothing in the
  repository calls was "confirmed dead", though whoever installs the package calls it. What can be reached from the entries of a
  `package.json` (`exports`, `main`, `module`, `types`) is alive now, also where these name compiled files that are not in the
  repository, and so are the members of each class that such a package makes objects of, but for the private ones. A `"private": true`
  package gives nobody anything, and what no entry leads to is judged as before.
