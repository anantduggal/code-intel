Fixed

- **A TypeScript type that is written with its module, `import("./shop").Shop`, is that type.** `callers` and `impact` name the calls on a value of it, as after
  `import type { Shop } from "./shop"`. Behind `import("./shop").Shop[]`, `import("./shop").Page<Shop>` or `keyof import("./shop").Shop` the whole declaration
  was missing. Existing graphs are rebuilt once.
