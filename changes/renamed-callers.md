Fixed

- **`code-intel review` tells a caller that you renamed or moved and that still uses what you removed.** You removed `rate`, and in the same change
  renamed the file or the function that calls it: the program is broken, and the review said nothing or only gave a warning. And a line is no
  longer called broken for a comment, a text, a variable of its own or another object's member with that name, nor where a package or another
  file gives the name now (`from taxes import rate`), whether you edited the line or not.
