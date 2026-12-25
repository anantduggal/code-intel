Fixed

- **Of several base classes the one that answers is asked.** `class Cart(First, Log)` loses its own `log()`: `diff-impact` read the call
  against `Log.log` where `First` stands for another class (`from shop import A as First`, or `First = A`), and said "will break" of a call
  that fits. And a base that comes before the others, or two that change places, let another method answer, and nobody was told: such a call
  is read against that method now. The graph knows the order: the link from a Python class with several bases to each of them says which
  one it is.
