# 0170. After an edit only those are read again who can see it, and that is known by name

**Status:** Accepted (`pipeline/py_shown.py`, `pipeline/ts_shown.py`, `pipeline/shown.py`, `code_intel/freshness/refresh.py`). Refines
[0017](0017-type-sources-join-the-incremental-cascade.md) and [0018](0018-import-sources-join-the-incremental-cascade.md).

## Context

After an edit of a Python file an update read the calls of every file again that has a link into it, imports through it, or had a call
typed there. Most edits change what a function does, and nothing that another file can see. One function more in pytest's `pathlib.py` had 23
files read again, and all of them came out as they were. That was half of the update.

## Decision

- **A file keeps what it shows**, statement by statement at its top level: a digest, and the names by which others know the statement.
  Of the body of a function that is what it returns and yields, the attributes and globals that it sets, and what leads there. Comments,
  docstrings, numbers and sums tell nobody anything.
- **An edit gives names**: those of the statements that are others now, came or went, and in the same file those that say one of them.
- **Every look for something in another file begins at a name in a text**, in one of six ways: an import of the name, a member of a module, by whatever
  name the file has it, a path in quotes, any word of who loads a file by its path, the parameter of a test that is called like a fixture, and a call
  of a name that only one file defines. So a name goes from file to file: who takes it sees it, and what that file shows by a statement that
  says it goes on from there, under the names of that statement.
- **Read again are only readers of the edited file**, as they were until now: the graph has noted for each file into which others the call tracer
  looked for it. The names say to which of these the edit is nothing. So never more files are read again than before.
- A module's `__getattr__`, a star import and a call of `globals()` have no name to begin at: an edit of one counts for every reader. Who has a
  link to a symbol that is no more is read again, too. A file that comes or goes, and a definition of a name that nobody imports, are told as
  before.

**Two guards hold the call tracer to it.** `test_no_file_sees_more_of_another_one_than_it_shows` hides from each file what all others do not
show, and `test_who_is_not_led_to_a_statement_by_a_name_has_the_same_links_without_it` what no name leads it to; its links have to stay the
same. Who teaches the tracer to look further into other files turns one of them red.

**TypeScript goes the same way, with fewer ways to a name**: an import of it, or a member of a module that is imported whole. Three things are
its own.

- A default export has no name that others say: each importer calls it as it likes. It is followed by what the import calls it.
- What no import brings, `declare global` and a module's augmentation, counts for whoever imports the file.
- `export const shop = make(open)` with a `make` from a package hands nothing on: nobody here knows what a package's function gives. Not where the
  tracer does know it, `ref` of Vue or `axios.create`, and not where the constant is no symbol of its own (`export const { a } = make(open)`), for
  then its users are linked to what it is made with.

## Alternatives

- **To keep every question that the tracer asks of another file, with a digest of its answer.** It is more exact: another value of the same
  class would be read by nobody. But each new look of the tracer needs a question of its own, and a forgotten one is a wrong link that
  stays. In one night the tracer got five.
- **To compare the edited file's new links with its old ones.** Its links say what it uses, not what it gives.
- **To go by the bare word**, wherever it stands. In large files every reader says `node` or `name`.

## Evidence

Lab, 24 December 2026, instructions of the processor, two runs a side, in both orders: one function more in pytest's `pathlib.py` 62.8 to 31.2
billion (4.7 to 2.5 seconds), in urllib3's `retry.py` 28.6 to 12.8 (2.2 to 1.1 seconds). The second guard on real projects, each file with all that no name
leads it to blanked: no other link in Flask (83 files), HTTPX (60), Requests (37), urllib3 (42 of 83).

## Consequences

- An edit inside a function costs the edited file and the stages that look at the whole graph.
- A whole build takes 3 to 4 % more, for the digests.
- A large merge wins little: in six of this project's own 389 files were read again and not 534, and 6 of them had another link.
- An edit of a returned value reads whoever says the function's name, also where the class stays the same.
- Statements that change places count as edited, with all between them: one may give a name another value for those behind it.
