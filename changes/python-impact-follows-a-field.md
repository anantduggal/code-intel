Fixed

- **Python impact follows fields that hold functions.** Impact of a callable stored in a class attribute follows the code that reads, sets
  or calls the field, including readers of an inherited field. Implicit uses remain possible, and the `callers` command keeps the original
  reference location. When a method or property shares a name with a field, the class's last binding determines which symbol callers reach.
  `tests-for` and `review` follow those field links to the tests, with possible routes marked as such.
