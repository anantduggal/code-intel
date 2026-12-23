Changed

- After a change of TypeScript or JavaScript files, `build --incremental` parses and links again only those files and the files
  that import them, directly or through others. Until now one changed file built the whole graph again.
