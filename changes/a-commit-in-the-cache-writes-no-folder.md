Changed

- **A review begins with less work when its commits were looked at before.** It wrote all files of both commits into folders before it looked for their
  graphs in the cache. A side whose graph is there has no folder now, in every language: a second review of the same change writes nothing.
  Where git writes a file otherwise than it holds it (line ends, an encoding, a filter), the folder is written as before.
