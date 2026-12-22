Fixed

- A build no longer says that a right graph "may be too shallow for impact analysis", nor prints how deep calls go from
  entry points. Both looked at web routes only, so a project without routes read four zeros.
