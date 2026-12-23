"""What the types built into JavaScript hold and return, as TypeScript's own library declares them (lib.es*.d.ts, 6.0).

``code_intel/tests/test_ts_builtins.py`` derives every set again from an installed TypeScript. A name here means the
built-in only where the file neither declares nor imports that name (``TsCallTracer.is_builtin``).
"""

# Generic interfaces that iterate over their first type argument.
ITERABLES = frozenset({
    "Array", "ArrayIterator", "AsyncGenerator", "AsyncIterable", "AsyncIterableIterator", "AsyncIteratorObject", "Generator", "Iterable",
    "IterableIterator", "IteratorObject", "MapIterator", "ReadonlyArray", "ReadonlySet", "RegExpStringIterator", "Set", "SetIterator",
    "StringIterator",
})  # fmt: skip
# Generic interfaces whose ``get`` returns their second type argument.
MAPS = frozenset({"Map", "ReadonlyMap", "WeakMap"})
PROMISES = frozenset({"Promise", "PromiseLike"})

# Methods of Array: those that call their callback with an element first, return one element, or return the same array type.
ARRAY_CALLBACKS = frozenset({
    "every", "filter", "find", "findIndex", "findLast", "findLastIndex", "flatMap", "forEach", "map", "some", "sort", "toSorted",
})  # fmt: skip
ARRAY_ELEMENT = frozenset({"at", "find", "findLast", "pop", "shift"})
ARRAY_SAME = frozenset({
    "concat", "copyWithin", "fill", "filter", "reverse", "slice", "sort", "splice", "toReversed", "toSorted", "toSpliced", "with",
})  # fmt: skip

# The same for Map, whose callback gets a value first.
MAP_CALLBACKS = frozenset({"forEach"})
MAP_VALUE = frozenset({"get", "getOrInsert", "getOrInsertComputed"})
MAP_SAME = frozenset({"set"})

# Functions that write members of the object given as their first argument.
WRITES_FIRST_ARGUMENT = frozenset(
    {"Object.assign", "Object.defineProperties", "Object.defineProperty", "Object.setPrototypeOf", "Reflect.defineProperty",
     "Reflect.set", "Reflect.setPrototypeOf"}
)  # fmt: skip
