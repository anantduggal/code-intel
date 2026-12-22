Fixed

- An update keeps the link between an API call in the TypeScript and its route. When only the route's file changed, the
  link was lost, stayed away when the route came back, and the call was still marked as matched.
