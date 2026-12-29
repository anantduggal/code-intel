# 0140. A review shows the contracts of the functions a change newly calls

**Status:** Accepted (`3a0e1e1` to `cdd8d81`; `code_intel/review/contracts.py`, `code_intel/review/libraries.py`).

## Context

A change that starts calling a function inherits that function's contract. The callee may return None as well as a
value, raise, need an event loop, a framework context or the caller's session, be deprecated, write files, commit a
transaction or call the network. It may also carry a weak spot of its own: a FIXME, an exception it swallows, a None
its annotation does not admit. None of that appears in the diff. A defect that lives in the callee therefore surfaces
where the change calls it, and a reviewer reading only the diff cannot see it.

## Decision

For each changed function, the review context lists the callees it newly relies on: the repository functions it
calls at HEAD and did not call at BASE, plus those it calls on a line the change added. Each callee carries the facts
read from its own body at HEAD with Python's `ast`, every one with a line number:

- returns None on some paths and a value on others, or is annotated as Optional;
- the exceptions it raises itself;
- what a caller must provide or be inside: an `await` (async def), the caller's session (a parameter named
  `session`, `db`, `conn`, `connection` or `cursor`), an app or request context a library's names need, a docstring
  precondition;
- deprecation: a `@deprecated` decorator, a deprecation warning, or a docstring that says so;
- side effects: a library call's effect, a transaction method (`x.commit()`), a file opened for writing, a rebound
  global;
- weak spots: a TODO/FIXME/XXX/HACK/BUG comment, a broad `except` that only passes, a return annotation that does not
  admit a None the function returns.

The section is capped at five callees, the most notable first, so it cannot push callers (the stronger evidence) out
of the prompt. One contract break is a finding (rule `unchecked-none`): the change newly calls a function that returns
None on some paths, and a line it added uses the result as an object (`x.attr`, `x[...]`, `f(...).attr`) with no
check in between.

Library knowledge lives in one data module, `code_intel/review/libraries.py`. Each `Library` entry names its public
documentation. A call or name gets an entry's fact only when it resolves to that library through the file's own
imports (aliases included); a parameter or local assignment shadows any import. An entry is a consumer's view, so it
does not apply when the repository under review is that library: the repository's own names are a root package or
module, and each package or module directly under a `src` folder at any depth.

### Coverage rule (stated before any measurement)

A library enters `LIBRARIES` only when all three hold:

1. its public documentation states the fact (an effect outside the process, or a name usable only inside a context);
2. the fact holds for every call the entry names, whatever the arguments (`open`'s mode is the one
   argument-dependent case, and it is read in code). An entry therefore names the documented functions one by one,
   never a whole module: a module also holds classes, exceptions and helpers that do nothing outside the process
   (`requests.Session()`, `shutil.which`, `subprocess.CalledProcessError`);
3. it belongs to one of these classes:
   - standard-library modules whose functions act outside the process: network (`urllib.request.urlopen`),
     processes (`subprocess`'s run functions and `Popen`), filesystem changes (`os` file functions, `shutil`'s copy,
     move, remove and archive functions), exit (`sys.exit`);
   - HTTP client libraries whose documentation describes their request functions as network I/O: `requests` (which
     the standard library's `urllib.request` documentation recommends for a higher-level interface) and `httpx`;
   - web frameworks whose documentation says a module-level name fails outside an app or request context: `flask`
     (an app context for `current_app` and `g`, a request context for `request` and `session`, one entry per page).
     Quart is left out: no page of its documentation states this.

A library outside this list is added only by amending this record, before it is measured.

## Alternatives

- **Infer contracts from names** (a function called `get_*` may return None). Names are not evidence, and a reviewer
  model guesses as well as a rule would.
- **Run a type checker over the callee.** That is more complete for None, but it needs the repository's environment
  installed, and it says nothing about context, deprecation or weak spots.
- **List every callee.** Most callees promise nothing notable. The section would crowd out callers and tests.

## Evidence

Unit specs on public, planted packages (`code_intel/tests/test_review_contracts.py`) cover each fact, the finding,
its negative controls (a guarded use, an `or` default, a callee that never returns None, a use on a line the change did
not add, a library member its documentation gives no effect), import resolution, a repository's own names and the
consumer-only rule. The record claims no measured effect on review quality. Its coverage rule is fixed first, so a
later measurement cannot shape which libraries are listed.

## Consequences

- Each newly called callee costs one parse of its function and one of its file's imports.
- The facts are read, not inferred. They miss a None that comes through a callee's own callees, and an effect behind
  an indirection that the file's imports do not show.
