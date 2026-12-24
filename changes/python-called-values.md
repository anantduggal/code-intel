Fixed

- **Python: a call of an object is linked to its `__call__`.** After `fail = Fail()`, `fail("...")` had no link, and neither had `self.check(x)` where
  `check` holds such an object or `make()(x)`, so `impact` on `Fail.__call__` named no caller. A call of a parameter or attribute declared
  `type[Cart]` is linked to `Cart`, and `self.Item()` to a class `Item` nested in the class. After `add = Cart().add`, `add(1)` is linked to `Cart.add`.
  A method that only a type checker sees (`if TYPE_CHECKING:`) is not what a call leads to: the method that Python runs is, where a base class has it.
