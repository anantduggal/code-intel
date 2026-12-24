Fixed

- **Python: code that assigns to a property is linked to it.** `app.debug = True` runs the setter of `debug`, and `del box.size` the deleter. Only code
  that reads a property had a link, so `callers` and `impact` left out the code that sets it. **Fewer wrong links:** on a class (`k: type[Box]`, `k = Box`)
  no getter runs, so `k.size` is linked as a use of the property and no longer as a call of it; so is `Box.size`, which had no link.
