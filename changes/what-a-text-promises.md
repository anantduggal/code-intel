Fixed

- **`code-intel review` no longer calls a true description untrue because the word "removed" is in it.** "The description says `X` is
  removed, but it is still there" now needs a sentence in which the change itself removes `X`, such as "Remove `X`" or "This change
  drops `X` and `Y`". A sentence about what a command deletes, what a message said or what was so before is no such promise.
