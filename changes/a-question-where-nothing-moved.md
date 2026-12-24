Changed

- **A question on a project where nothing changed compares nothing any more.** Since questions are answered for the code as it is, each
  one asked git five times and compared every file, also when nothing had changed. Now the graph keeps a note of what lay on the disk when
  it was last found up to date, and a question looks whether all of it is still there.
