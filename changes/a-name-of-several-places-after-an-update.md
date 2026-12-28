Fixed

- **An update keeps the calls of a Python name that can come from several places.** With `try: from a import x`, `except ImportError: from b import x`,
  where `a` itself takes `x` from another module, calls through `x` could be gone after an edit of a file near it, though a full build has them, or stay
  at the old place when the edit was made several files away. And files that saw nothing new were read again for it. Each graph is built anew once.
