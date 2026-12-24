Added

- **Python: who reads and who sets `router = APIRouter()`.** Only a name in capitals at the top of a file was known, so `callers router` found
  nothing, though each route of the file is made with it. Every name that a statement at the top of a file sets is there now, with who reads
  it and who sets it, to what, also through an import under another name. As a field, it is found by its name, `router` or
  `shop/users.py:router`, and stands in no search, group or list of dead code. A name that a function, a class or one field has keeps its
  answer, with the variables named below it. Existing graphs are rebuilt once.
  A review that brings the graph up to date names the first of these users in the order of a fresh build; they stood behind all others.
