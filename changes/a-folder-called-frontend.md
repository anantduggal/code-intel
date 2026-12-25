Fixed

- **A project with its pages in a folder `frontend/` at its top gets the same routes for its requests as with any other name of the folder.**
  Where a class sends them, `new Api().get("/items/7")`, and its base address comes from a class that extends it or is set from outside
  (`api.base = "/v2"`), the request was linked to the wrong route, as if it were certain, or kept the old one after an edit. Through an
  interface it had no route. A file in that folder and one of the same name at the top were taken for each other, so a page lost its route or
  got that of the other. The folder no longer counts as an app because of its name: where a server in it and one at the top have the same
  route, both are possible, unless the folder has a `package.json`.
