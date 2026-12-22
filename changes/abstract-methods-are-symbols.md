Fixed
- **A method that an abstract TypeScript class declares is a symbol, and calls through the class lead to it.**
  `abstract class Report { abstract print(): void; end() { this.print() } }` had no symbol for `print`, so the call in `end`
  led nowhere, and nobody was shown as its caller. In Yarn's own repository, 578 of the 684 calls to such methods have a
  link now, and none had one before. Existing graphs are rebuilt once.
