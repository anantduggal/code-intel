Security

- **A stored graph is read as data and runs nothing.** `code-intel build --incremental` and the other commands that read
  `.code-intel/` trusted what lies there, and a repository can bring that folder with it. So can a pull request, in the
  GitHub Action. A stored graph that holds anything but a graph is refused, and the next build makes it new. The search
  hook of `code-intel setup --grep-hook` starts the Python that runs it, and no program that a file in that folder names.
  Update if you run code-intel on repositories or pull requests of people you do not know.
