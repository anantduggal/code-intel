Fixed

- **A Python function that imports a function of its own name is linked to it.** A public wrapper (`def pager(): from .impl
  import pager; return pager()`) had no link to what it wraps: the call was taken for recursion. So a change of the inner
  function had no caller, and everything that uses the public one was missing. Existing graphs are rebuilt once.
