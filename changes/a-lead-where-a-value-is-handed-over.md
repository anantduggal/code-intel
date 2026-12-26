Changed

- **A review by a model is told where Go code hands a value over as an interface that its type does not satisfy any more.** `return order` names neither the method that `Order` has
  lost nor the type, so no search leads there. The same holds where the interface embeds one more, also one of the standard library.
