Changed

- **After an edit of something that a TypeScript file exports fewer files are read again.** An update read whoever imports the file, directly or
  through others, if the file showed anything else than before. Now only those to whom a name of the edited statement leads: another prop type
  is nothing to who imports a helper from the same file.
  - Your next build builds the graph once in full.
