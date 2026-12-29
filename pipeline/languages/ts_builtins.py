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
# Aliases of the library for a type with the members of their first argument, or some of these.
SAME_MEMBERS = frozenset({"NonNullable", "Omit", "Partial", "Pick", "Readonly", "Required"})

# Members of every ordinary object type, from ``interface Object`` in TypeScript's lib.es5.d.ts.
OBJECT_MEMBERS = frozenset({
    "constructor", "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable", "toLocaleString", "toString", "valueOf",
})  # fmt: skip


# The library's types that have the members of the type they are given: ``Readonly<{ id: string }>``.
SAME_MEMBERS = frozenset({"NonNullable", "Omit", "Partial", "Pick", "Readonly", "Required"})

# Methods of Array: those that call their callback with an element first, return one element, or return the same array type.
ARRAY_CALLBACKS = frozenset({
    "every", "filter", "find", "findIndex", "findLast", "findLastIndex", "flatMap", "forEach", "map", "some", "sort", "toSorted",
})  # fmt: skip
#: The methods that read an array and leave it as it is, or only in another order.
ARRAY_READS = ARRAY_CALLBACKS | {"at", "concat", "entries", "includes", "indexOf", "join", "keys", "slice", "values"}
ARRAY_ELEMENT = frozenset({"at", "find", "findLast", "pop", "shift"})
ARRAY_SAME = frozenset({
    "concat", "copyWithin", "fill", "filter", "reverse", "slice", "sort", "splice", "toReversed", "toSorted", "toSpliced", "with",
})  # fmt: skip
# Those that put elements into it -> which of their arguments these are.
ARRAY_ADDS = {"fill": slice(0, 1), "push": slice(None), "splice": slice(2, None), "unshift": slice(None)}
# Those that give back another list with more in it -> which of their arguments come to it.
ARRAY_JOINS = {"concat": slice(None), "toSpliced": slice(2, None), "with": slice(1, None)}
# Those that give back the very list they are called on (ECMA-262, 23.1.3: they return the object itself).
ARRAY_ITSELF = frozenset({"copyWithin", "fill", "reverse", "sort"})
# Those that hand the list to their callback, too -> after how many other arguments.
ARRAY_HANDS_ITSELF = {
    "every": 2, "filter": 2, "find": 2, "findIndex": 2, "findLast": 2, "findLastIndex": 2, "flatMap": 2, "forEach": 2, "map": 2,
    "reduce": 3, "reduceRight": 3, "some": 2,
}  # fmt: skip
# All of them.
ARRAY_METHODS = ARRAY_CALLBACKS | ARRAY_ELEMENT | ARRAY_SAME | ARRAY_ADDS.keys() | ARRAY_HANDS_ITSELF.keys() | {
    "entries", "flat", "includes", "indexOf", "join", "keys", "lastIndexOf", "toLocaleString", "toString", "values",
}  # fmt: skip

# The same for Map, whose callback gets a value first.
MAP_CALLBACKS = frozenset({"forEach"})
MAP_VALUE = frozenset({"get", "getOrInsert", "getOrInsertComputed"})
MAP_SAME = frozenset({"set"})

# And for Promise, whose callback gets what it is fulfilled with.
PROMISE_CALLBACKS = frozenset({"then"})
PROMISE_SAME = frozenset({"catch", "finally"})

# Functions of the platform that read an object they are given and write nothing on it; the second ones give back what it holds, so that
# an object in it goes on. The same test calls each one in Node. (https://tc39.es/ecma262, https://webidl.spec.whatwg.org/#idl-dictionaries)
ONLY_READ = frozenset({
    "Array.isArray", "Boolean", "Headers", "JSON.stringify", "Object.hasOwn", "Object.keys", "Request", "Response", "String", "URLSearchParams",
    "structuredClone",
})  # fmt: skip
GIVE_WHAT_IT_HOLDS = frozenset({"Object.entries", "Object.freeze", "Object.values"})

# Functions that write members of the object given as their first argument.
WRITES_FIRST_ARGUMENT = frozenset(
    {"Object.assign", "Object.defineProperties", "Object.defineProperty", "Object.setPrototypeOf", "Reflect.defineProperty",
     "Reflect.set", "Reflect.setPrototypeOf"}
)  # fmt: skip
