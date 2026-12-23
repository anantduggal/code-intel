Fixed

- **Python: a method whose name is given to its own object has a user.** `self.call_method("_render", ...)` in Jinja had no link to `_render`,
  nor `self.helper("_saferepr", ...)` in pytest one to the function beside the class. Both were called dead. `callers` and `impact` show such
  a call now as a possible use (0.6).
