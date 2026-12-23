Changed
- Pytest now removes each passing test’s `tmp_path` directory as soon as the test finishes.
  Failed tests keep their files for debugging. The development extra now requires pytest 7.3.1 or newer.
