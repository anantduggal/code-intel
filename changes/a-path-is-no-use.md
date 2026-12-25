Fixed

- **An import from `./Card` is no use of a function `Card` that the file lost.** A review said of `import { size } from './Card'` that it still uses
  the component `Card`, only because the file has its name. What stands in the quotes of an import is not read as code any more, unless the file is gone.
