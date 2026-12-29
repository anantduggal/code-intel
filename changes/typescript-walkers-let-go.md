Changed

- `code-intel build` holds less memory while it traces the calls of TypeScript and JavaScript: of what the walk of a
  file wrote down on its way, only the places of its calls and what they tell their callbacks are kept for the end.
