Fixed

- **With `--db` of another repository git is asked there, too.** `code-intel prepush --base BRANCH --db OTHER/.code-intel/graph.db`, typed
  elsewhere, looked for the branch in the folder it was typed in, and `callers` held OTHER's graph against that folder's `HEAD`. Now `--repo`
  stands for the repository that the graph is of, unless it is typed. `code-intel docs --db ...` reads the code and the history there, too;
  its pages still go into the repository one stands in.
