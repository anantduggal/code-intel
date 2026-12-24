Changed

- **An edit in a TypeScript or JavaScript project is answered sooner.** After an edit an update traced every file again that imports the
  edited one, directly or through others. Now it asks first whether the edited file shows them something else. The inside of a function
  hardly ever does: then only the edited file is read. A review of such a change is ready sooner, too.
  - Your next build builds the graph once in full.
