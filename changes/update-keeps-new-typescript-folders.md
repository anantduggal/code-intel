Fixed
- **An update of a graph built with `--frontend` keeps its folders right.** A TypeScript or JavaScript file in a new folder
  came without that folder and the links from it, until the next full build. The folder is added now, and it goes when its
  last file goes.
