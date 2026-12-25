Fixed

- **A default export that a change takes away is told, with every file that imports it.** `export default function Card` became `export function Card`: each
  `import Card from './Card'` failed, and `review` and `diff-impact` said nothing, for the function was still there. Whatever name a file gives to the default
  that it imports, its lines are named now, and `export { default as Card } from './Card'` too.
