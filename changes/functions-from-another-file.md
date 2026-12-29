Fixed

- A function that another TypeScript or JavaScript file gives out in a list, and that a loop over the list calls
  (`for..of`, `forEach`, `map`), is linked to the class that it names there, also where the caller's file has a class of
  the same name.
