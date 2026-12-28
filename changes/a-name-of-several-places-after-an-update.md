Fixed

- **After an edit, calls through a Python name that several files hand on lead where a full build has them.** With `try: from a import x`,
  `except ImportError: from b import x`, where `a` itself takes `x` from another module, calls through `x` could be gone after an edit of a file near
  it. They could also stay at the old place: when the edit was made several files away, or when `a` was edited together with the file that it takes `x`
  from. And files that saw nothing new were read again. Each graph is built anew once.
