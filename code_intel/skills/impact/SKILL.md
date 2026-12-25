---
name: code-intel-impact
description: Finds what breaks if a function, method or class changes - its callers one to three levels up and the tests that reach it. Use before editing X, or when asked what depends on X.
---

# Impact of changing X: who is affected, step by step, and which tests to run

**Rule:** ask `code-intel impact <X>` once. It has followed every name that it lists, to the depth you asked for; do what it says is left, and only that.

One call walks the graph to the depth you ask for. Then it searches the files for X and for each name whose users it lists, and
prints the lines of code, settings and scripts that name one of these and that no link explains. So what the list may lack stands
in the answer: no second call for the names in it, neither `callers` nor `sites` nor Grep, but where the answer itself gives the command. The server's `impact` tool says the same
as the command: use one of the two.

## Steps

1. **Ask once:** `code-intel impact <X> --depth 2` (the depth that the question asks for; without `--depth` to the end). An ambiguous
   name lists candidates: rerun with `--pick N`. "...and N more" under a table: rerun with a larger `--limit`.
2. **It says "Whole":** no user is missing. Go to step 4. "Whole, but for who asks for a route or an event by its text": only the lines
   with that text are left, see step 3.
   With "Whole" or without it, it can add "Before you rename or delete `x`: N more lines in settings and scripts have the word as a command
   of its own, a key, in a comment, or as a part of a path, an option or a longer word", and the command that shows them. Run it then, once, and read these lines: one that means X changes with it. For any
   other question or change leave them: by its form such a line does not run X; only its name can break there.
3. **Else decide what it says is left, and only that.** Read 3-5 lines around each line that it names.
   - "no link says what is meant there": the receiver's type, the object passed or the string decides.
   - "in settings, scripts or pages": a use if it means X (`"module:X"`). There is no def to list: name the file and line.
   - "hands one of these on as a value" (a table, a registry, a callback): is the name it is kept under in the list, then who reads that is
     there, too. Else `code-intel sites <that name>` shows who runs it from there. Add `--name` if the graph has no symbol of that name (a
     key of an object); write a field with its type (`Type.field`).
   - "A route is asked for by its path and an event by its text": read these lines, too. One is a use if it asks for this route or event.
     Others may ask from outside of the project: say so.
   - What had no room is one command away, and the answer says which. "Not looked at", or "N lines for M more names": `code-intel callers` for
     each name that it gives there. "N more lines in M files (`...` has them all)": the command that stands there. For no other names.
   - "outside the graph with one of these names, but in no line that can use it": nothing to read there.
   - **A line that is a use puts the def around it on the list.** If the answer has that def already, it has its users, too. Else ask
     `code-intel impact` for it, for the steps that are left.
4. **Users marked `possible`** are in the list, also under "Whole". Read the def at `where`: keep it if its receiver can be X's type,
   else leave it out.
5. **"Inside itself"** names the lines in which X uses itself, a class in its own methods, and the headers of its own methods. They are no users, and change with X.
6. **Tests to run:** the line "Tests that reach it", and the tests among the lines you decided. Run the narrowest first.
7. **Answer:** level 1 first, then level 2, each item as `path:Qualified.name` (the def that contains the call; a method defined more than once in its
   file, a Java overload or several Rust trait impls, adds its parameter types: `Counter.add(String)`).
   Leave out the target itself and anything the question excludes (tests, examples).

## Graph gap or real absence
- No user at all, also with "Whole": not "nothing breaks". Look for registration (decorators, entry points, URL routes, plug-in
  tables): who calls X from there does not name it.
- The receiver of an open line has no type (`self._adapter.init_db()`, `obj.run()`): read the attribute's assignment to decide.

## Do this (each fixes a measured loss)
- Go to the depth the question asks for: two levels means level 2 as well.
- Credit a call inside a nested function to the nested def.

## Before you answer (gate)
- [ ] Every line that it left open was read and decided, and every possible user; "Whole" without a "but" leaves no line open.
- [ ] Before a rename or a delete: where it counts lines that only have the word, you have read them.
- [ ] Each line that proved to be a use has its def in the list, with that def's own users as far as the question goes.
- [ ] Each item is the innermost def containing a call, ranked by level.
