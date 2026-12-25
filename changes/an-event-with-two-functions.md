Fixed

- **`impact` finds who sends an event also for the second function that is given for it.** After `bus.on('order:done', { before, after: () => load() })`
  it said "none found" for `after`, though a page sends 'order:done'.
