Fixed

- **A page keeps its request whatever other files the project has.** With `next = (path) => fetch("/api/v1" + path)`, `next("/orders")` in a page was a
  request or none, by whether another file with such a function came before it in the alphabet. It is a request in every case now, also where no route
  of the project answers it. Existing graphs are rebuilt once.
