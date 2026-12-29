Fixed

- A review no longer flags a new function as possibly unused when its caller makes a definite call
  and then another call that only looks like a match. The order of the calls no longer matters.
