Fixed

- **A review no longer calls a variable a use of a method that you removed.** `untracked = files() | seen` was reported as "still uses
  `untracked`" when a method of that name went in the same change. A name that is only set or declared there is no use of it now, in every
  language that code-intel reads. All else is told as before.
