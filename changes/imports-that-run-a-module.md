Fixed

- **`code-intel dead` no longer calls an import unused that is there to run its module.** `from . import tasks` in a Celery program, or
  `import shop.models` before the tables are made: no code reads the name, so the import was listed, and whoever deleted it lost the tasks
  or the tables. An import of a module of your project that registers, calls or changes something as it runs is off the list now, unless
  an import above it in the same file has run the module already. `from shop.models import Order`, where nobody reads `Order`, is still
  listed, and the reason names the line of what else that import runs. Comments that keep the imports of a whole file (`# ruff: noqa: F401`,
  `# flake8: noqa`, `# pylint: disable=unused-import`) are read, too. And of `import anyio.lowlevel` beside `import anyio` and `anyio.run(..)`
  the reason now says that `anyio.lowlevel` is never read, no longer that `anyio` is not.
