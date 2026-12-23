Fixed

- **Packages of a repository with several projects are found.** `from shop.tax import tool` had no link when `shop`
  stands in `packages/shop/src` or in a folder that the settings of the build tool or of pytest give to import from. A
  package in any other folder, `lib/` included, is linked as possible. Existing graphs are rebuilt once.
  - A package that lies in several projects without an `__init__.py` (a namespace, as `opentelemetry` in OpenTelemetry's
    18 projects) is one package, as in Python: imports between the projects have their links.
  - A file deep in such a package no longer takes the folder above it for a place to import from: `grpc` beside
    `.../otlp/proto/grpc/` is the library.
