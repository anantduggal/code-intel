Fixed

- TypeScript member-removal reviews use the receiver at each access after its guards and assignments. An unresolved guard only makes the access it affects tentative.
