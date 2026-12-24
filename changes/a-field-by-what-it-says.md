Fixed

- **A field that is only written in another way is no changed field.** `diff-impact`, the pull request report, the MCP tool and the
  explorer compared the words of a field. So `kind = 'a'` that became `kind = "a"`, brackets around a value or a type, `{ 'a': 1 }` that
  became `{ a: 1 }`, or `0X1F` and `0x1f` were a change, with everybody who reads the field. They compare what it says now, in Python,
  TypeScript, JavaScript, Go and Rust. Text in a JSX element is still compared as it stands.
  - A comma that makes a tuple is a change: `names = ("admin")` that became `names = ("admin",)`, Rust's `(u8)` and `(u8,)`, a pattern
    `/,/` that became `/;/`, or a hole in a JavaScript array were passed over in silence.
  - A field of a TypeScript interface or class whose name stands in quotes (`"total": number`) is a field like any other.
