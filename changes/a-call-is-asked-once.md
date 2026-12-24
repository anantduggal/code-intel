Fixed

- **A build asks once what a Python call is made on.** For each call without a target it was worked out a second time, and where a name is set from
  itself many times (`x = x.next()` in loop after loop) the second look doubled the time.
