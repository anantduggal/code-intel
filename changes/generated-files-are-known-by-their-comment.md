Fixed

- A function that returns the words "do not edit", or a decorator named `@generated`, made a review treat the whole file as
  generated. The words count only in a comment or in the module's docstring now.
