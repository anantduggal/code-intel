Changed

- **The first review of a project starts from the graph that is already built.** After `code-intel build`, a review built the whole graph of the base commit once more.
  Now it takes whichever kept graph the fewest files differ from, of a build, a question or an earlier review, on any branch and with uncommitted edits, and reads
  only those files again. The result is the graph of a whole build, link for link. Existing graphs are rebuilt once.
