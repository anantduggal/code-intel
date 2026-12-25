Fixed

- **A review rests only on graphs that this machine's own builds and reviews made.** They note each one in the repository's git folder, and a build that updates a
  graph asks the same. The first build after the upgrade that has something to do reads the whole project,
  and so does a first review that comes before it; stored embeddings stay, and a damaged file of them is made anew.
  A project that commits `.code-intel/` gets the quick start from its own graphs again.
  With the GitHub Action at `@main` each run is a whole build until the next push to the default branch, and pays for embeddings again if the workflow sets a key for
  a paid service. **If your workflow names the Action by a commit**
  (`code-intel-pr@<sha>`), change it to a newer commit or to `@main`, and if a CI job of your own carries `.code-intel/` between runs, let it carry
  `.git/code-intel/`, too: else each run is a whole build.
