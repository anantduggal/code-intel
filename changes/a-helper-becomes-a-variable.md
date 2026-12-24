Fixed

- **A review no longer reports a helper as gone that became a variable, an import or a parameter.** Where a function had a small
  function of its own inside, and `text = name_text` stands there now, every use of `text` was reported as "removed but still
  used". Such a use is silent now where the name is bound on every way to it. Where one way has nothing, or what stands there is
  known to be no function, it is told as before.
