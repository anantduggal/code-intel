Fixed

- **The explorer's browser tests open no window on a Mac.** Run with another `HOME`, their Chrome asked for a keychain that is not
  there, a macOS window came up for each one, and the tests waited for it until they gave up.
