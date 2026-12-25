Fixed

- **A review by the `claude` program says when its answer was cut.** An answer that reached the model's limit just behind an issue was read as a whole
  one, with the issues that came by then and no word of the rest. It ends with "the review reached its output token limit" now, as with an API key.
