Fixed

- **A removed Go function is called a break for others only where a release promised it.** Go lets any module import a
  package outside `internal`, so the review took every exported function for public API, also in a program that nobody
  imports. It now asks the module's stable releases, by Go's own rule: a tag from v1 on that is no
  pre-release and whose go.mod names this module. The highest one from before the change counts, on whatever branch its tag
  stands, and each one that lies inside the change. A change that gives the module its next major version (`/v2`) breaks
  nobody. Where a clone does not hold the releases, the review says that it could not tell, and why.
