Changed

- **In a project with large settings or translation files the answer after an edit comes sooner.** The search for definitions that a settings file
  names by path went through every character of each one twice. Now one sign that every such path has is looked for first. In umami, with 3.3 MB
  of them, 0.21 s became 0.01.
