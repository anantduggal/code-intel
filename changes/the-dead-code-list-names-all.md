Fixed

- **The explorer's dead-code list names everything that it counts.** Over the whole graph it listed only communities of three and more,
  so in a small project it said "2 confirmed dead" above an empty list, and it stopped at 200 communities. What is in no such community
  is listed by name now, with its file, line and reason, and a click selects it.
