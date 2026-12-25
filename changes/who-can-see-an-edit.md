Changed

- **After an edit in a Python file you wait about half as long.** The files that use the edited one are read again only if they can see what
  changed. Before, every one of them was. One function more in pytest's `pathlib.py` read 23 other files again, and now none.
  - A whole build takes 3 to 4 % longer: each file keeps a digest of what it shows to others.
  - Your next build builds the graph once in full.
