"""Pipeline modules for code intelligence graph construction."""

import hashlib
from pathlib import Path


# When the same source would now give a different stored graph, add a permanent graph_changes/<unique-name>.txt
# describing why. Parallel changes then combine without agreeing on a number. Names alone determine the format,
# so correcting an explanation does not force a rebuild. Keep the manifest's integer representation.
def _graph_format() -> int:
    folder = Path(__file__).with_name("graph_changes")
    names = sorted(path.name for path in folder.iterdir() if path.suffix == ".txt" and path.is_file())
    if not names:
        raise ValueError("No graph format markers installed in pipeline/graph_changes")
    return int.from_bytes(hashlib.sha256("\0".join(names).encode()).digest())


GRAPH_FORMAT = _graph_format()

# Earlier numbered formats. 2: nested defs are nodes, defs under
# module-level blocks are extracted, override_dispatch edges (2026-12-16). 3: receivers typed through chains,
# re-exports, aliases, guards and unions (2026-12-17). 4: classes nested in defs are nodes; an import of a name
# without a node binds nothing to its module's File; receivers typed through unannotated returns and unpacked
# declared tuples; a function-local import alias binds next to a module-level import (2026-12-17). 5: a slice of a
# declared list or sequence keeps its declared type; an item taken out of a declared dict, list or set (``get``,
# ``pop``, ``setdefault``, ``values()``, ``items()``, ``copy()``) has the declared item type; an element of a class
# that declares its ``__iter__``, or of a union whose members' elements agree, has that type; ``for a, b in it``
# unpacks the declared element of ``it`` (2026-12-17). 6: base classes and annotations resolve as call tracing
# resolves names (pipeline.type_names): ``click.Group`` is the class, not an ExternalModule ``click`` (2026-12-17).
# 7: ``from m import n`` binds only what m binds: m's own import of n is followed, never a same-named definition
# elsewhere, and a name m doesn't bind is recorded on the importing File as an unbound import (2026-12-17).
# 8: a bare name means the class Python's scoping gives it there (pipeline.class_scope): ``class Child(Parent)`` in one
# test method no longer extends another test's ``Parent`` (2026-12-21). 9: ``self.m()`` that no base answers reaches the
# subclasses' ``m`` and the class an attribute ``m`` holds (2026-12-21). 10: a file behind a link that leads out of
# the repository is not read (2026-12-22). 11: nor is one behind a link to a file that git ignores (2026-12-22).
# 12: rebuild databases whose compressed columns could have been damaged by an update (2026-12-22).
# 13: a project file behind a link that leads out of the repository is not read either (2026-12-22).
# 14: a name is followed through star imports and through packages in ``src/``, ``lib/`` and beside a script, and a dotted
# path written as text names a definition (2026-12-22).
# 15: a name that comes through ``__all__`` from star
# imports in branches may be each of them (2026-12-22).
# 16: a module has its name back when the package beside it goes, which an update had lost (2026-12-22).
# 17: two forms of valid TypeScript that the grammar rejects keep the symbols and calls around them (2026-12-22).
# 18: Rust glob lookups respect import visibility and follow long re-export chains (2026-12-22).
# 18: in TypeScript and JavaScript, functions inside functions, class fields that hold functions and the methods of interfaces
# are nodes, as are the functions in an object that a function returns; an import is no longer a call; a value links to what
# built it and its readers to the value; and every tracked source file is read, whatever its folder is called (2026-12-22).
# 18: a Python function that imports its own name calls the imported one (2026-12-22).
