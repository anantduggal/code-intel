Changed

- **Every issue of `code-intel review` says how severe it is, and the worst come first.** High: a wrong result
  without a word, a crash, lost data or a security hole, in an ordinary use. Medium: one of these in a special but real use,
  or an error message, a refused valid input or a clear slowdown in an ordinary one. Low: the rest. Each issue is shown whole.
  Where two at one place are shown as one, as with Claude, which is asked twice, the graver one keeps its words and its grade,
  and the other is in the notes with its own; until now it was gone. Of a change that is so long that it is read in parts, what two
  parts say of one place is told twice, unless it is word for word the same; until now the second one was gone. It is the same in
  the terminal, the pull request comment and `--format json`, with each model, and `--fail-on high|medium|low` goes by it, also in
  the plain review by Codex. The old
  words (blocker, major, minor) say how well an issue is proven, and that is now their name: in the JSON `severity` is high,
  medium or low, `proof` has the old word, and `counts` and `proof_counts` go with them. So that a script can tell, its `schema` is
  `code-intel.review/2` now.
