Changed

- **`code-intel build --incremental` leaves a group alone when one of its members comes or goes.** The id of a group was made of all its members, and
  the text that `query` searches for each of them held the name of the group. So one function more wrote the links and the texts of the whole group
  again. Now the first member gives the id, no text names the group, and a text is made again when something that it reads has changed: the symbol,
  its file, its calls. In 24 commits of four open projects updates made 1,970 texts again in place of 45,777, and the graph and each text were those
  of a whole build. A group is still found by its name. The first update after this version is a whole build, and local vectors are made once anew.
