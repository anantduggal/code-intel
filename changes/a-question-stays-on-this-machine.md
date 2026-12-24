Changed

- **A question never goes to the net.** In a clone made without its files or trees (`git clone --filter`), git fetches what it has not
  got, and the first question waited for that. It goes by what is there now. In a clone without trees (`tree:0`) the files that change
  together are left out until you run `code-intel build`, which fetches; a question after a pull keeps what that build knew.
  - A git before 2.44 cannot be told so and goes on fetching.
