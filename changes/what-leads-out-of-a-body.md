Changed

- **After an edit in the body of a TypeScript function you wait about a third less for the answer in a large project.** Of a function without a
  written return type its callers learn from the body what they get, so an update took any line of it for one that they can see, and read whoever
  imports the file again, directly or through others. Now only what leads to the returned value counts. In umami one more line in `getWebsite`
  read 1,059 files again.
  - An edit inside a callback that fills or sets what the function around it returns was missed: whoever uses the result kept the links from before.
  - Your next build builds the graph once in full.
