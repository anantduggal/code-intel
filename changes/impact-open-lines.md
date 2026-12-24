Changed

- **`impact` names the lines that may use it and that no link explains, and says "whole" only where nobody can be missing.** In the same call it
  searches your files for the name that you ask about and for the names whose users it lists. It names by file and line: a call like `thing.price()`,
  where nobody can say what `thing` is, or where it is an interface or a `Protocol` that your class fits; a line in settings, scripts or pages, such as
  `on_pay = "lib:duty"`; a line that hands a function, a class or a component on as a value, such as `{"a": table}`, or to a decorator of the project, since who runs it
  from there need not name it; and code in a string, such as `lib.pay(4)` for `python -c`. So your
  agent need not ask `callers` for each name again. The answer says "Whole up to 3 steps" only where there is no such line and no file is missing in the
  graph, and how many users are only possible. A name that very many files have is not looked at, and the answer names it. `code-intel impact` and
  `code-intel callers` print the same as the server's tools, and `--json` has it as `lines_without_a_link`; `impact --json` has `lines_beside_the_code`,
  `handed_on`, `inside_itself`, `not_looked_at` and `whole` besides. Cured with it: with a depth, who calls the code that makes one is no longer left out of the `impact` of
  a constructor; names with a `$` in JavaScript, TypeScript and Java are searched for, too, and `$price` is no longer taken for `price`; and `callers`
  calls a line "not it" only where that is known.
