Added

- **Rust: the graph knows who reads and who sets each field.** `order.paid`, `order.total += 1`, `Order { paid: true }`, `order.lines[0] = line`,
  patterns, tuple and variant fields count, each with its line and with what is put in, also inside `assert!`, `println!` and `matches!`.
  `Order { total, .. } => *total = 1` sets it, too. `&mut order.total`, which others may set, counts as possible. Asked for `Price.rate`, where `rate` is a
  field and a method, `callers` and `impact` answer for both.
