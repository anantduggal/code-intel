Fixed

- **Python: a class named through its module, `shop.views.View` after `import shop.views`, is found everywhere.** As a base class, a
  parameter's or a result's type, in `isinstance`, and before `.make()` it had no link; only a direct call `shop.views.run()` had one.
  A parameter whose default names a module (`def run(kit=kit)`) may be that module: the link is possible, as a caller can hand in another.
