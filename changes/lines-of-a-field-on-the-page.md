Fixed

- **The page that `explore` opens says at which lines a field is only possibly read or set.** Of a function that surely reads `price.amount` in line 4 and
  perhaps in line 5, where `either` is a `Price` or a `Cost`, it said "reads it in lines 4, 5". It says "4, 5 (uncertain)" now, as `callers` does.
