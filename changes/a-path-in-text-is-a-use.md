Fixed

- **A definition that is named only by its path in a string is not called dead any more.** Python: `{"card": "shop.cards.charge"}`,
  as settings, plug-in tables and lazy imports write it, had its link to `charge`, but the dead-code check did not count it.
