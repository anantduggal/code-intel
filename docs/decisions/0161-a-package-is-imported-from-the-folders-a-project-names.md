# 0161. A package is imported from the folders that a project names

**Status:** Accepted.

## Context

`from shop.tax import tool` names no folder. Python looks for `shop` in the folders of its search path, which the source
does not tell. The resolver knew the top of the repository, `src/` and `lib/`. A repository with several projects
(`packages/shop/src/shop`) had no link from a project's tests to its code, nor from one project to another.

## Decision

An outermost package can only be imported from the folder that holds it. So the repository's files say which folders come
into question, and the projects' settings say which of them are searched:

- **Certain**: the top of the repository, a project's own folder, its `src/` (the two layouts of the
  [Python Packaging User Guide](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/)), and each
  folder that the settings of a project around it give to import from (below). A project is a folder with
  `pyproject.toml`, `setup.py`, `setup.cfg`, `tox.ini` or a settings file of pytest.
- **Possible** (0.6): any other folder, if the file there has the name. A library may have it too, so the import keeps its
  link to the outside.
- **A package without `__init__.py` may lie in several folders**
  ([PEP 420](https://peps.python.org/pep-0420/)): `opentelemetry` in OpenTelemetry's 18 projects. As in Python's own path
  finder, all of them are the package together, and the next part of the name is looked for in each. A folder with
  `__init__.py`, or a module file, ends the search.
- **When several folders hold the same file of a package**, the one in the importing file's own project is meant. If there is
  none, each is possible.
- **A file in a package is imported from the folder that its project is installed from**, not from a folder on the way that
  has no `__init__.py`. So `grpc` in `src/opentelemetry/exporter/otlp/proto/grpc/` is the library, not the package itself.
  A file in no package is a script: Python looks beside it first.
- **What goes through a possible import is possible**, also from a third file.
- A name of Python's own library is that library's.

The settings that give a folder are those that the tool itself defines for it:

| Tool | Settings |
|---|---|
| [setuptools](https://setuptools.pypa.io/en/latest/userguide/package_discovery.html) | `package-dir`, `packages.find.where`, and the same in `setup.cfg` and `setup.py` |
| [Hatch](https://hatch.pypa.io/latest/config/build/) | `packages`, `sources`, `dev-mode-dirs` |
| [Poetry](https://python-poetry.org/docs/pyproject/) | `packages` with `from` |
| [PDM](https://backend.pdm-project.org/build_config/) | `package-dir` |
| [uv](https://docs.astral.sh/uv/concepts/build-backend/) | `module-root` |
| [Maturin](https://www.maturin.rs/config.html) | `python-source` |
| [scikit-build-core](https://scikit-build-core.readthedocs.io/en/latest/configuration/index.html) | `wheel.packages` |
| [pytest](https://docs.pytest.org/en/stable/reference/customize.html) | `pythonpath`, from the first file that has settings for pytest |

A tool that is not in the table costs no link: its folder is possible.

## Alternatives

- **Take a folder that any setting names.** No table to keep. But `exclude = ["vendor"]` of a linter names `vendor/` too,
  and made its copy of a library the certain one, where Python takes the installed library.
- **Take any folder that holds the package as certain.** `redis.py` in a project's own `clients/` is not what `import
  redis` gives.

## Consequences

- A package under a `lib/` that no setting names is possible, where it was certain.

## Evidence

`test_imports_from_project_folders.py`, `test_imports_across_projects.py` (Python runs the example and says where each import
leads). In flask at 49943b5a, whose examples are projects of their own, 21 import and call links are new; 9 of them
replace 7 links that led out of the repository, though the code is in it.
