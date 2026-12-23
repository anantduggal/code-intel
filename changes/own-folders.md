Security

- **A build deletes and copies only folders that it made, also when a repository brings a `.code-intel` of its own.** What lay in
  `.code-intel/graphs`, or in a folder `graphs` beside the file that `--db` names, was taken for older graphs of ours. Now a folder
  counts as a graph only with a name that a build gives, and nothing else is read, copied or deleted. A build stops
  when `.code-intel` is a link or holds one, and says which. Worktrees can still share one graph through a link: every question is
  answered, and you build it where it lies, or name it with `--db`. A graph from before builds were kept in `graphs/` is still
  read, and the next build after it is a full one. Update if you build repositories of people you do not know.
