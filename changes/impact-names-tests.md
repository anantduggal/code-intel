Fixed
- **`impact` over MCP says how to get what it cuts.** It named ten test files at most, no test by its line, and never more
  than 200 symbols. `include=["all"]` now lists every symbol and every test with file and line, and each cut list names
  that call. Code that uses a symbol without calling it is no longer named a caller, and a helper, or a file that only
  imports the symbol, is no longer counted as a test.
  - A pytest fixture whose name starts with `test` is no longer counted as a test, in `tests-for` either, also when `fixture`
    is imported under another name.
