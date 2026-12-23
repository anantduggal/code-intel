Security

- **What code-intel writes in a repository stays there, also when the repository brings a link.** A link could take a file of
  code-intel, or a whole folder of them, to another place on your disk. Now the review's cache, the search hook and its index
  are not written while `.code-intel` is a link or holds one, and the command names the link; what is stored there is still
  read. `setup --review`, `synthesize` and `backfill-features` refuse a folder that a link takes out of the repository, and
  replace a file that is a link. Plain `setup` still follows a linked `.claude`, `.codex` or `.cursor`, and adds only its own
  entry. Update if you use code-intel in repositories of people you do not know.
