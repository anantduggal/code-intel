Fixed

- **A React component that you wrap is not told as gone.** After `const Card = observer(...)` with the same `export default Card`, a review
  said that each file with `import Card from "./card"` will fail. A default import is followed to what is the default of that file now, also where
  that has another name, none, or comes from another file. Where nothing is the default any more, each use is told as before.
