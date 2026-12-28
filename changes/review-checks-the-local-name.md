Changed

- **Reviews spend less time checking removed names in TypeScript and JavaScript.** When a file still uses a name or imports it under an alias,
  the review checks whether a local declaration gives it another meaning. It now checks only the names it needs and remembers each answer
  while looking through the file.
