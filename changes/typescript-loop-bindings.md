Fixed

- TypeScript callers include methods reached through the parts of a loop's item, such as the key and the value of a Map entry or the places of a tuple.
  Objects given to an overloaded API keep their field writes where all overloads share the field's declaration.
