Fixed

- **A Vue or Svelte component that changes to `<script setup>` is no lost default.** `review` and `diff-impact` said of its file that it "has no default
  export any more", an error with every file that imports it, though nothing breaks: a component is the default of its file, whatever its script says. The
  same for a file that says `export * as default from "./all"` now. And a deleted component without an
  `export default` that others still import is told now, too.
