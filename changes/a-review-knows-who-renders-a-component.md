Fixed

- **A review knows who renders a component and who uses a hook.** `code-intel review` counted calls alone, so a React component or a hook that
  a change touches had no users in the blast radius, however many pages use it.
