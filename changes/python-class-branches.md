Fixed

- **Python: a method that stands in an `if`, `try` or `with` of a class body is a method.** It had no symbol, so nothing could be asked
  about it and its calls were the class's. The same for a nested class and an attribute's type, for example under `if TYPE_CHECKING:`.
