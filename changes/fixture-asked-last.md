Changed

- **Dead code in a large Python project takes less time.** Whether a function is a fixture of pytest was looked up in a list of all fixtures of
  the project, also for one without a decorator, which can be none.
