Changed

- **`code-intel review` with Codex is one agent that searches your project through the code graph.** The graph has your change built in already. The agent gets what you write about the change and the diff, of a small change with the
  code around it, and looks up whatever it needs, inside of the pull request and outside of it: what the change alters and who uses that, also by an interface or by an old name, the code of any name, any lines of any file, and a text
  anywhere in the project. It hands in each issue as soon as it has proven it, so what it found stands also when the review is ended early. Such a review says why, calls itself `incomplete` and ends with exit 2. The agent begins when
  the graph is ready. A large change is read in parts by two or three agents side by side, so it can cost three times as much as a small one, usually up to about 1.20 dollars with gpt-6.2-sol at the standard speed. What you say is
  wanted, in the description or in a comment, a docstring or the docs that the change adds, is not among the issues, but for one graded high or not at all, and one that the agent takes for a security hole, a secret that gets out or
  lost data. `--fail-on` still counts what is left out so, unless the words stand in a text that you give with `--description`. Without a graph the review is as it was.
