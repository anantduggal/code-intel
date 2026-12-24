Fixed

- **`explain` goes on where the code calls an interface or a base class.** It stopped at the method that the interface declares, or at that of
  the base class, and the classes that do the work were only named or not there at all. Now their code stands in that place, also where it
  never says a word of your question, and a field that holds a function (`match: Match = matchAll`) brings the function along. Asked how hono
  finds the handler of a request, the answer has its routers. In TypeScript, JavaScript, Python, Go and Rust, as far as the graph knows who
  implements what.
