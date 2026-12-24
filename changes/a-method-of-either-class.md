Fixed

- **A method that is taken from an object before it is called has its caller.** After `generate = Python().generate`, the call
  `generate(tree)` had no link, and at the top of a module `go = models.Far.go` hid `Far.go` from who calls `go()`. And with the type
  checker on, a method or a property of one of two classes leads to both: after `x = Net()`, `if c: x = Tax()` and `run = x.run`, the call
  `run(1)` was linked to `Net.run` alone, and as certain. A call that leads to one function in two ways counts once.
