# 0171. Red needs a reason in the change

**Status:** Accepted (`review/heads.py`, `review/call_fits.py`, `pr/verdict.py`). Takes the step that
[0152](0152-only-a-direct-use-will-break.md) left open.

## Context

Every direct user of a changed function was "will break", as only the certainty of the link decided. In a sample of 161 merged commits of
11 projects (our own among them), 2,483 times a direct user was told so where only a function's body had changed. In 24 the line that uses
it was altered in the same commit; all 24 were read, and the signature forced none. Where parameters were added, removed, renamed or
reordered (optional additions and type changes apart), 39 of 68 were altered, the most that can have had to be. Of the 25 not touched, 21
still fitted, all in our own project, 19 of them users of one function. By that count the check `--fail-on will-break-outside` would have
failed 73 of the 127 commits in which every changed function that was compared had changed its body only.

## Decision

- **The walk through the graph says "use it directly".** It cannot know more, and `impact`, which is asked before a change, says
  no more.
- **`diff-impact` asks what became of the declaration.** Only the body: "use it directly", it may behave differently.
- **"Only the body" is found by exclusion.** All else that the declaration says is compared, as it reads and not as it is laid out.
  A list of the kinds of change that matter would let the next kind pass as a body.
- **Of the body of a type only what is told by itself is left out.** An abstract method or `__slots__` is no symbol of its own, and
  `Cart(1)` gives all parts of a Rust tuple struct at once, so a change of these is one of the type. A part without `pub` is one for the
  type's own module alone: nobody else can name it, or build the type by its parts.
- **What a diff adds is no change of a body.** A constructor that a class did not have can refuse who built one so far.
- **"Will break" needs a reason that can be shown**: the name is gone or cannot be seen from there any more, or the call, as it stands
  after the change, is refused. Python is asked by its binding rules, Go by the judge of the review, which reads the types, TypeScript,
  JavaScript, Rust and Java by how many arguments a call gives and to which parameters. JavaScript refuses nothing by a count.
- **Anything else is "may not fit", with what changed.** So is a call that nobody can read: `price(*row)`, a function that is handed on.
- **Only who names the function is asked for its parameters.** Who requests the route that runs it, has a value that is made with it
  (`log` of `const log = createLogger("a")`), or has a function without a name written in it, sees nothing of them.
- **A file is told where its own code breaks**: a script, a test, the line that makes such a value. One that only names the function there
  (`app.get("/orders", list)`) is no alarm.
- **The key `will_break` stays** in the JSON, in the check and in the MCP tool's `include`.

## Alternatives

- **Other words for the old tier.** The one caller that breaks would still stand among all that do not.
- **Rules by the kind of change alone.** "Other parameters" is red for 21 calls that fit. The call decides, not the kind.

## Consequences

- `will_break` holds fewer rows, in `impact` none. Who wants every direct user adds `may_not_fit` and `uses_it`.
- The check fails for what will break, and wherever the parameters are different and nobody can tell that a call fits: a React component, C
  and C++, `price(*row)`, a function that is handed on, a parameter of another type. In TypeScript a type that takes all that it took
  (`number | string` for `number`) fits, and one that can no longer be left out takes no `undefined` any more: that call "may not fit"
  unless a value is written there. The check passes who only gets another result; the report names them.
- A parameter that only has another name is no change where a call gives by the place: TypeScript, JavaScript, Go, Rust, Java and C. Names that
  stand in another place among the same types are told, `(from, to)` that becomes `(to, from)`, since nothing else shows that a call gives one for
  the other. In TypeScript that holds wherever the name stands: `a is Row`, `keyof typeof row`, in a callback, for a part of a tuple. Python can
  give by name, so the report names who calls it.
- A type parameter of TypeScript that is new or gone is that default for who calls the function, if it has one (`<T, R = T>`). Without a default
  it is no change either for a call that writes no types, unless a type that was there names it now. For a class that implements
  the interface it is a change: the compiler refuses the old method (TS2416). A call that writes its type arguments breaks where the function
  takes another number of them (TS2558).
- An annotation that comes where Python had none says nothing new of a call (PEP 484: without one it is `Any`), and so do the arguments of a
  generic that had none. That holds without a decorator, or under one from the standard library: another one can read the annotation when it runs.
  Another type is told to a call that gives this parameter, or may. One that takes all that it took is not, where the text and Python's own classes
  prove it: `str` to `str | None`, `list[int]` to `Iterable[int]`; of what can be written to, a `list` or a `dict`, only with the same parts.
- A Go type in other words (`any` for `interface{}`, `os.FileMode` for `fs.FileMode`) is no changed type.
- The types of what a call gives are asked in Go alone. A changed type is "may not fit" elsewhere, and so is a call of a name with several
  signatures in TypeScript, unless none of them takes so many arguments. A TypeScript type that only has another name (`type Id = string`; for
  a parameter also an interface with the same members) is no changed type.
- A call in a Rust macro is counted by its commas, and "may not fit" where one can be of something else (a closure).
- An interface that asks for one method more: who says that it implements it is told where it lacks that, in TypeScript and Rust. In Go
  nobody says so, and the place that hands a value over as the interface breaks: the build of the graph knows both types there, and those of
  the standard library, and names the one that surely lacks the method (`lacks` on the link). To compare the lines of the links afterwards
  was tried; it was wrong for `*sql.DB`, and for two values on one line. The graph has no link from a Java type to its interface yet. Who
  takes such a value or calls it is asked for nothing: to tell them that "nobody can tell" was tried, and the check failed for it on merged
  commits in which nothing was broken.

## Evidence

`test_who_breaks.py`. The count: lab, one run, the changes told apart by the grammars, every altered line beside a changed body read.
