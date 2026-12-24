Fixed

- **An agent that asks the server who calls something hears of every use of it.** Of a class that is only used as a type, of a React hook and of a
  component the tool `callers` said "0" and "No calls to it were found", while `code-intel callers` named their users. The tool gives both lists now.
  - Who runs it: a component that renders it or uses the hook is a caller, too, and the callers of a class are those of its methods as well
    (`ship [use.py:4] (Function) at 5, calls send`), after those that call the class itself.
  - Who refers to it in other ways, each with its lines: `4 refer to it in other ways: 1 imports it, 2 use it as a type, 1 uses it as a value`.
    This line stands there also when 50 callers fill the answer.
  - The command names two more, as the tool does: a method that makes one of its own class, and in Go, Rust and C a function that calls itself.
