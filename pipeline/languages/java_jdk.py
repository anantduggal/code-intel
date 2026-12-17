"""JDK facts for Java call resolution. A call on a JDK type is counted, never linked. The facts type values: call
arguments for overload choice, and a call chain's receivers (``carts.get(0).total()``: ``get`` on a ``List<Cart>`` is a
Cart, so ``total`` can be linked). The direct supertypes of common JDK types, the boxed primitives, the return types and
constants of the JDK methods that arguments are most often built from, and what generic JDK types' methods return."""

from __future__ import annotations

import re

BOX = {
    "boolean": "Boolean",
    "byte": "Byte",
    "short": "Short",
    "char": "Character",
    "int": "Integer",
    "long": "Long",
    "float": "Float",
    "double": "Double",
}
UNBOX = {v: k for k, v in BOX.items()}

# JDK facts used only to type call arguments for overload choice (never to link): return types that hold for any
# receiver, String's methods, the boxes' parse/valueOf and their constants
JDK_ANY_RETURNS = {
    "toString": "String",
    "hashCode": "int",
    "equals": "boolean",
    "getClass": "Class",
    "compareTo": "int",
    "getMessage": "String",
    "getSimpleName": "String",
    "getName": "String",
    "ordinal": "int",
    "length": "int",
    "size": "int",
    "isEmpty": "boolean",
    "intValue": "int",
    "longValue": "long",
    "doubleValue": "double",
    "floatValue": "float",
    "booleanValue": "boolean",
    "charValue": "char",
    "byteValue": "byte",
    "shortValue": "short",
}
JDK_STRING_RETURNS = {
    **dict.fromkeys(
        (
            "substring",
            "trim",
            "strip",
            "toUpperCase",
            "toLowerCase",
            "replace",
            "replaceAll",
            "concat",
            "repeat",
            "intern",
            "valueOf",
            "format",
            "join",
            "formatted",
        ),
        "String",
    ),
    **dict.fromkeys(("startsWith", "endsWith", "contains", "matches", "equalsIgnoreCase", "isBlank"), "boolean"),
    "charAt": "char",
    "indexOf": "int",
    "lastIndexOf": "int",
    "codePointAt": "int",
    "toCharArray": "char[]",
    "getBytes": "byte[]",
    "split": "String[]",
}
JDK_STATIC_RETURNS = {(b, "valueOf"): b for b in UNBOX} | {
    ("Integer", "parseInt"): "int",
    ("Long", "parseLong"): "long",
    ("Double", "parseDouble"): "double",
    ("Float", "parseFloat"): "float",
    ("Short", "parseShort"): "short",
    ("Byte", "parseByte"): "byte",
    ("Boolean", "parseBoolean"): "boolean",
}
# How many parameters the JDK's functional interfaces' one abstract method takes: a lambda passes to one of them only
# with that many, which tells overloads apart that differ in a functional parameter (`setAll(T[], IntFunction)` and
# `setAll(T[], Supplier)`)
FUNCTIONAL_ARITY: dict[str, int] = {
    **dict.fromkeys(
        (
            "Runnable",
            "Callable",
            "Supplier",
            "BooleanSupplier",
            "IntSupplier",
            "LongSupplier",
            "DoubleSupplier",
            "PrivilegedAction",
            "PrivilegedExceptionAction",
        ),
        0,
    ),
    **dict.fromkeys(
        (
            "Function",
            "Consumer",
            "Predicate",
            "UnaryOperator",
            "IntFunction",
            "LongFunction",
            "DoubleFunction",
            "ToIntFunction",
            "ToLongFunction",
            "ToDoubleFunction",
            "IntPredicate",
            "LongPredicate",
            "DoublePredicate",
            "IntConsumer",
            "LongConsumer",
            "DoubleConsumer",
            "IntUnaryOperator",
            "LongUnaryOperator",
            "DoubleUnaryOperator",
            "IntToLongFunction",
            "IntToDoubleFunction",
            "LongToIntFunction",
            "LongToDoubleFunction",
            "DoubleToIntFunction",
            "DoubleToLongFunction",
            "FileFilter",
        ),
        1,
    ),
    **dict.fromkeys(
        (
            "BiFunction",
            "BiConsumer",
            "BiPredicate",
            "BinaryOperator",
            "Comparator",
            "ToIntBiFunction",
            "ToLongBiFunction",
            "ToDoubleBiFunction",
            "IntBinaryOperator",
            "LongBinaryOperator",
            "DoubleBinaryOperator",
            "ObjIntConsumer",
            "ObjLongConsumer",
            "ObjDoubleConsumer",
            "FilenameFilter",
        ),
        2,
    ),
}
JDK_CONSTANTS = (
    {
        (b, c): p
        for b, p in (
            ("Integer", "int"),
            ("Long", "long"),
            ("Short", "short"),
            ("Byte", "byte"),
            ("Character", "char"),
            ("Double", "double"),
            ("Float", "float"),
        )
        for c in ("MAX_VALUE", "MIN_VALUE")
    }
    | {(b, c): p for b, p in (("Double", "double"), ("Float", "float")) for c in ("NaN", "POSITIVE_INFINITY", "NEGATIVE_INFINITY")}
    | {("Boolean", "TRUE"): "Boolean", ("Boolean", "FALSE"): "Boolean"}
)

# final JDK classes: a parameter of one accepts that class only (and null), whatever the argument's type
JDK_FINAL = frozenset(
    {
        "String",
        "Integer",
        "Long",
        "Short",
        "Byte",
        "Character",
        "Boolean",
        "Double",
        "Float",
        "Class",
        "StringBuilder",
        "StringBuffer",
        "UUID",
        "Locale",
        "Optional",
        "Duration",
        "Instant",
        "Pattern",
        "Matcher",
        "Method",
        "Constructor",
        "Field",
    }
)
OBJECT_METHODS = frozenset({"getClass", "hashCode", "equals", "toString", "clone", "finalize", "notify", "notifyAll", "wait"})

# Direct supertypes of common JDK types. With them a JDK-typed argument is checked against an overload's parameter by
# static typing instead of counting as unknown: on commons-lang, `Strings.CS.equals(cs1, cs2)` with CharSequence
# arguments otherwise picks equals(String, String), and a StringBuffer argument cannot tell format(.., StringBuffer)
# from format(.., B extends Appendable). Consulted only for names that are JDK types where they are used (see _jdk).
_JDK_DIRECT: dict[str, tuple[str, ...]] = {
    "Object": (),
    "CharSequence": (),
    "Comparable": (),
    "Serializable": (),
    "Appendable": (),
    "Cloneable": (),
    "Iterable": (),
    "AutoCloseable": (),
    "Closeable": ("AutoCloseable",),
    "Flushable": (),
    "Readable": (),
    "Runnable": (),
    "Constable": (),
    "ConstantDesc": (),
    "String": ("CharSequence", "Comparable", "Serializable", "Constable", "ConstantDesc"),
    "AbstractStringBuilder": ("Appendable", "CharSequence"),
    "StringBuilder": ("AbstractStringBuilder", "Serializable", "Comparable"),
    "StringBuffer": ("AbstractStringBuilder", "Serializable", "Comparable"),
    "Number": ("Serializable",),
    **dict.fromkeys(("Integer", "Long", "Float", "Double"), ("Number", "Comparable", "Constable", "ConstantDesc")),
    **dict.fromkeys(("Short", "Byte"), ("Number", "Comparable", "Constable")),
    "Character": ("Serializable", "Comparable", "Constable"),
    "Boolean": ("Serializable", "Comparable", "Constable"),
    "BigInteger": ("Number", "Comparable"),
    "BigDecimal": ("Number", "Comparable"),
    "AtomicInteger": ("Number",),
    "AtomicLong": ("Number",),
    "AtomicBoolean": ("Serializable",),
    "AtomicReference": ("Serializable",),
    "Collection": ("Iterable",),
    "SequencedCollection": ("Collection",),
    "List": ("SequencedCollection",),
    "Set": ("Collection",),
    "SequencedSet": ("Set", "SequencedCollection"),
    "SortedSet": ("SequencedSet",),
    "NavigableSet": ("SortedSet",),
    "Queue": ("Collection",),
    "Deque": ("Queue", "SequencedCollection"),
    "AbstractCollection": ("Collection",),
    "AbstractList": ("AbstractCollection", "List"),
    "AbstractSequentialList": ("AbstractList",),
    "AbstractSet": ("AbstractCollection", "Set"),
    "ArrayList": ("AbstractList", "RandomAccess", "Cloneable", "Serializable"),
    "RandomAccess": (),
    "LinkedList": ("AbstractSequentialList", "Deque", "Cloneable", "Serializable"),
    "HashSet": ("AbstractSet", "Cloneable", "Serializable"),
    "LinkedHashSet": ("HashSet", "SequencedSet"),
    "TreeSet": ("AbstractSet", "NavigableSet", "Cloneable", "Serializable"),
    "Map": (),
    "SequencedMap": ("Map",),
    "SortedMap": ("SequencedMap",),
    "NavigableMap": ("SortedMap",),
    "ConcurrentMap": ("Map",),
    "AbstractMap": ("Map",),
    "HashMap": ("AbstractMap", "Cloneable", "Serializable"),
    "LinkedHashMap": ("HashMap", "SequencedMap"),
    "TreeMap": ("AbstractMap", "NavigableMap", "Cloneable", "Serializable"),
    "ConcurrentHashMap": ("AbstractMap", "ConcurrentMap", "Serializable"),
    "Iterator": (),
    "ListIterator": ("Iterator",),
    "Enumeration": (),
    "Optional": (),
    "BaseStream": ("AutoCloseable",),
    "Stream": ("BaseStream",),
    "Supplier": (),
    "Function": (),
    "BiFunction": (),
    "Consumer": (),
    "BiConsumer": (),
    "Predicate": (),
    "BiPredicate": (),
    "UnaryOperator": ("Function",),
    "BinaryOperator": ("BiFunction",),
    "Callable": (),
    "Comparator": (),
    "Throwable": ("Serializable",),
    "Exception": ("Throwable",),
    "Error": ("Throwable",),
    "RuntimeException": ("Exception",),
    "IllegalArgumentException": ("RuntimeException",),
    "IllegalStateException": ("RuntimeException",),
    "NullPointerException": ("RuntimeException",),
    "UnsupportedOperationException": ("RuntimeException",),
    "IndexOutOfBoundsException": ("RuntimeException",),
    "ArrayIndexOutOfBoundsException": ("IndexOutOfBoundsException",),
    "StringIndexOutOfBoundsException": ("IndexOutOfBoundsException",),
    "ClassCastException": ("RuntimeException",),
    "ArithmeticException": ("RuntimeException",),
    "NumberFormatException": ("IllegalArgumentException",),
    "UncheckedIOException": ("RuntimeException",),
    "IOException": ("Exception",),
    "InterruptedException": ("Exception",),
    "ReflectiveOperationException": ("Exception",),
    **dict.fromkeys(
        (
            "ClassNotFoundException",
            "NoSuchMethodException",
            "NoSuchFieldException",
            "IllegalAccessException",
            "InstantiationException",
            "InvocationTargetException",
        ),
        ("ReflectiveOperationException",),
    ),
    "ExecutionException": ("Exception",),
    "TimeoutException": ("Exception",),
    "CloneNotSupportedException": ("Exception",),
    "Class": ("Serializable", "GenericDeclaration", "Type", "AnnotatedElement", "Constable"),
    "Type": (),
    "AnnotatedElement": (),
    "GenericDeclaration": ("AnnotatedElement",),
    "Member": (),
    "AccessibleObject": ("AnnotatedElement",),
    "Executable": ("AccessibleObject", "Member", "GenericDeclaration"),
    "Method": ("Executable",),
    "Constructor": ("Executable",),
    "Field": ("AccessibleObject", "Member"),
    "ParameterizedType": ("Type",),
    "TypeVariable": ("Type",),
    "WildcardType": ("Type",),
    "GenericArrayType": ("Type",),
    "Annotation": (),
    "Enum": ("Comparable", "Serializable", "Constable"),
    "Date": ("Serializable", "Cloneable", "Comparable"),
    "Calendar": ("Serializable", "Cloneable", "Comparable"),
    "GregorianCalendar": ("Calendar",),
    "TimeZone": ("Serializable", "Cloneable"),
    "Locale": ("Cloneable", "Serializable"),
    "TemporalAmount": (),
    "TemporalAccessor": (),
    "TemporalAdjuster": (),
    "Temporal": ("TemporalAccessor",),
    "Duration": ("TemporalAmount", "Comparable", "Serializable"),
    "Instant": ("Temporal", "TemporalAdjuster", "Comparable", "Serializable"),
    "Writer": ("Appendable", "Closeable", "Flushable"),
    "StringWriter": ("Writer",),
    "PrintWriter": ("Writer",),
    "BufferedWriter": ("Writer",),
    "OutputStreamWriter": ("Writer",),
    "FileWriter": ("OutputStreamWriter",),
    "StringReader": ("Reader",),
    "BufferedReader": ("Reader",),
    "InputStreamReader": ("Reader",),
    "FileReader": ("InputStreamReader",),
    "ByteArrayInputStream": ("InputStream",),
    "ByteArrayOutputStream": ("OutputStream",),
    "EOFException": ("IOException",),
    "FileNotFoundException": ("IOException",),
    "Reader": ("Readable", "Closeable"),
    "InputStream": ("Closeable",),
    "OutputStream": ("Closeable", "Flushable"),
    "FilterOutputStream": ("OutputStream",),
    "PrintStream": ("FilterOutputStream", "Appendable"),
    "Buffer": (),
    "CharBuffer": ("Buffer", "Comparable", "Appendable", "CharSequence", "Readable"),
    "Pattern": ("Serializable",),
    "MatchResult": (),
    "Matcher": ("MatchResult",),
    "Charset": ("Comparable",),
    "Thread": ("Runnable",),
    "Executor": (),
    "ExecutorService": ("Executor", "AutoCloseable"),
    "Future": (),
    "ThreadFactory": (),
    "BitSet": ("Cloneable", "Serializable"),
    "UUID": ("Serializable", "Comparable"),
}


def _jdk_closure() -> dict[str, frozenset[str]]:
    out: dict[str, frozenset[str]] = {}

    def supers(t: str, seen: frozenset = frozenset()) -> frozenset[str]:
        if t not in out:
            acc = {t, "Object"}
            for d in _JDK_DIRECT.get(t, ()):
                if d not in seen:
                    acc |= supers(d, seen | {t})
            out[t] = frozenset(acc)
        return out[t]

    for t in _JDK_DIRECT:
        supers(t)
    return out


JDK_SUPERS = _jdk_closure()  # JDK type -> itself and all its supertypes
JAVA_LANG = frozenset(
    {
        "Object",
        "CharSequence",
        "Comparable",
        "Appendable",
        "Cloneable",
        "Iterable",
        "AutoCloseable",
        "Readable",
        "Runnable",
        "String",
        "AbstractStringBuilder",
        "StringBuilder",
        "StringBuffer",
        "Number",
        "Integer",
        "Long",
        "Float",
        "Double",
        "Short",
        "Byte",
        "Character",
        "Boolean",
        "Throwable",
        "Exception",
        "Error",
        "RuntimeException",
        "IllegalArgumentException",
        "IllegalStateException",
        "NullPointerException",
        "UnsupportedOperationException",
        "IndexOutOfBoundsException",
        "ArrayIndexOutOfBoundsException",
        "StringIndexOutOfBoundsException",
        "ClassCastException",
        "ArithmeticException",
        "NumberFormatException",
        "InterruptedException",
        "ReflectiveOperationException",
        "ClassNotFoundException",
        "NoSuchMethodException",
        "NoSuchFieldException",
        "IllegalAccessException",
        "InstantiationException",
        "CloneNotSupportedException",
        "Class",
        "Enum",
        "Thread",
        "Record",
    }
)


# What generic JDK types' methods return, as templates over the receiver's type arguments ($0, $1), keyed by the type
# that declares the method and (name, arity); an arity of None matches any. A subtype finds them through JDK_SUPERS
# (an ArrayList is a List) or _GENERIC_SUPERS. Only calls whose value is one of the type arguments, or a type built
# from them, are listed: `remove` is not, since List.remove(int) returns an element and remove(Object) a boolean.
def _all(template: str, arity: int | None, *names: str) -> dict[tuple[str, int | None], str]:
    return {(name, arity): template for name in names}


_FIRST_LAST = _all("$0", 0, "getFirst", "getLast", "removeFirst", "removeLast")
GENERIC_RETURNS: dict[str, dict[tuple[str, int | None], str]] = {
    "Iterable": {("iterator", 0): "Iterator<$0>"},
    "Collection": _all("Stream<$0>", 0, "stream", "parallelStream"),
    "Stream": {
        **_all("Stream<$0>", 1, "filter", "limit", "skip", "peek", "takeWhile", "dropWhile"),
        **_all("Stream<$0>", None, "sorted", "distinct"),
        **_all("Optional<$0>", 0, "findFirst", "findAny"),
        **_all("Optional<$0>", 1, "min", "max"),
    },
    "List": {("get", 1): "$0", ("set", 2): "$0", ("subList", 2): "List<$0>", ("listIterator", None): "ListIterator<$0>"},
    "SequencedCollection": _FIRST_LAST,
    "Queue": _all("$0", 0, "peek", "poll", "element", "remove"),
    "Deque": {**_FIRST_LAST, **_all("$0", 0, "peekFirst", "peekLast", "pollFirst", "pollLast", "pop")},
    "SortedSet": _all("$0", 0, "first", "last"),
    "NavigableSet": {**_all("$0", 1, "floor", "ceiling", "higher", "lower"), **_all("$0", 0, "pollFirst", "pollLast")},
    "Map": {
        **_all("$1", 1, "get", "remove"),
        **_all("$1", 2, "getOrDefault", "put", "putIfAbsent", "replace", "computeIfAbsent", "computeIfPresent", "compute"),
        ("merge", 3): "$1",
        ("values", 0): "Collection<$1>",
        ("keySet", 0): "Set<$0>",
        ("entrySet", 0): "Set<Entry<$0,$1>>",
    },
    "SortedMap": _all("$0", 0, "firstKey", "lastKey"),
    "NavigableMap": {
        **_all("$0", 1, "floorKey", "ceilingKey", "higherKey", "lowerKey"),
        **_all("Entry<$0,$1>", 1, "floorEntry", "ceilingEntry", "higherEntry", "lowerEntry"),
        **_all("Entry<$0,$1>", 0, "firstEntry", "lastEntry", "pollFirstEntry", "pollLastEntry"),
    },
    "Entry": {("getKey", 0): "$0", ("getValue", 0): "$1", ("setValue", 1): "$1"},
    "Iterator": {("next", 0): "$0"},
    "ListIterator": {("previous", 0): "$0"},
    "Optional": {**_all("$0", 0, "get"), **_all("$0", 1, "orElse", "orElseGet"), ("orElseThrow", None): "$0"},
    "Supplier": {("get", 0): "$0"},
    "Callable": {("call", 0): "$0"},
    "Future": {("get", None): "$0", ("resultNow", 0): "$0"},
    "CompletableFuture": {("join", 0): "$0", ("getNow", 1): "$0"},
    "AtomicReference": {**_all("$0", 0, "get", "getPlain", "getAcquire"), **_all("$0", 1, "getAndSet", "getAndUpdate", "updateAndGet")},
    "ThreadLocal": {("get", 0): "$0"},
    "Reference": {("get", 0): "$0"},
}
# generic JDK types JDK_SUPERS does not list, by the type whose templates they share
_GENERIC_SUPERS = {
    **dict.fromkeys(("ArrayDeque", "ConcurrentLinkedDeque", "LinkedBlockingDeque"), "Deque"),
    **dict.fromkeys(("PriorityQueue", "BlockingQueue", "LinkedBlockingQueue", "ArrayBlockingQueue", "ConcurrentLinkedQueue"), "Queue"),
    **dict.fromkeys(("Stack", "Vector", "CopyOnWriteArrayList"), "List"),
    **dict.fromkeys(("EnumMap", "IdentityHashMap", "WeakHashMap", "Hashtable", "ConcurrentSkipListMap"), "Map"),
    **dict.fromkeys(("CopyOnWriteArraySet", "ConcurrentSkipListSet", "EnumSet"), "Set"),
    **dict.fromkeys(("WeakReference", "SoftReference", "PhantomReference"), "Reference"),
    "CompletionStage": "CompletableFuture",
}
_ANNOTATION = re.compile(r"@[\w.]+(?:\([^)]*\))?\s*")


def type_arguments(type_text: str) -> tuple[str, list[str]]:
    """(simple name, type arguments) of a declared type: ``java.util.Map<String, List<Cart>>`` is ``("Map",
    ["String", "List<Cart>"])``. A raw type or an array has no arguments."""
    text = _ANNOTATION.sub("", type_text).strip()
    head, bracket, rest = text.partition("<")
    name = head.strip().rsplit(".", 1)[-1]
    if not bracket or not rest.endswith(">"):
        return name, []
    args, depth, current = [], 0, []
    for ch in rest[:-1]:
        if ch == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
            continue
        depth += (ch == "<") - (ch == ">")
        current.append(ch)
    return name, [*args, "".join(current).strip()]


# What the lambda passed as argument N of a generic JDK method receives, by its parameters' types, written with the
# receiver's type arguments: `carts.forEach(c -> ..)` on a `List<Cart>` gives `c` a Cart
_EACH = ("$0",)
LAMBDA_PARAMS: dict[str, dict[tuple[str, int], tuple[str, ...]]] = {
    "Iterable": {("forEach", 0): _EACH},
    "Collection": {("removeIf", 0): _EACH},
    "List": {("replaceAll", 0): _EACH, ("sort", 0): ("$0", "$0")},
    "Iterator": {("forEachRemaining", 0): _EACH},
    "Map": {
        ("forEach", 0): ("$0", "$1"),
        ("replaceAll", 0): ("$0", "$1"),
        ("computeIfAbsent", 1): ("$0",),
        ("computeIfPresent", 1): ("$0", "$1"),
        ("compute", 1): ("$0", "$1"),
        ("merge", 2): ("$1", "$1"),
    },
    "Stream": {
        **{
            (m, 0): _EACH
            for m in (
                "filter",
                "map",
                "flatMap",
                "mapToInt",
                "mapToLong",
                "mapToDouble",
                "forEach",
                "forEachOrdered",
                "anyMatch",
                "allMatch",
                "noneMatch",
                "peek",
                "takeWhile",
                "dropWhile",
            )
        },
        **{(m, 0): ("$0", "$0") for m in ("sorted", "min", "max")},
    },
    "Optional": {(m, 0): _EACH for m in ("ifPresent", "ifPresentOrElse", "map", "flatMap", "filter")},
}


def generic_return(type_text: str, method: str, arity: int) -> str | None:
    """The declared type of ``method``'s value on a receiver of the generic JDK type ``type_text``, its type arguments
    put in (``List<Cart>``, ``get``, 1 -> ``Cart``); None when the table does not say, or an argument is a wildcard
    with no upper bound."""
    name, args = type_arguments(type_text)
    template = next(
        (t for base in _generic_bases(name) for k in ((method, arity), (method, None)) if (t := GENERIC_RETURNS.get(base, {}).get(k))), None
    )
    return _fill(template, args) if template is not None else None


def lambda_param(type_text: str, method: str, arg: int, param: int) -> str | None:
    """The type of parameter ``param`` of the lambda passed as argument ``arg`` of ``method`` on a receiver of the
    generic JDK type ``type_text``, its type arguments put in (``List<Cart>``, ``forEach``, 0, 0 -> ``Cart``); None
    when the table does not say, or the argument is a wildcard with no upper bound."""
    name, args = type_arguments(type_text)
    params = next((p for base in _generic_bases(name) if (p := LAMBDA_PARAMS.get(base, {}).get((method, arg)))), None)
    return _fill(params[param], args) if params is not None and param < len(params) else None


def _fill(template: str, args: list[str]) -> str | None:
    """``template`` with ``$i`` replaced by the upper bound of type argument ``i``; None when one has none."""
    if not args:
        return None
    out = template
    for i, arg in enumerate(args):
        bound = upper_bound(arg)
        if f"${i}" in out and bound is None:
            return None
        out = out.replace(f"${i}", bound or "")
    return None if "$" in out else out


def upper_bound(arg: str) -> str | None:
    """What a type argument guarantees a value is: ``Cart`` for ``Cart`` and ``? extends Cart``; None for ``?`` and
    ``? super Cart``, which promise only Object."""
    if arg.startswith("? extends "):
        return arg.removeprefix("? extends ").strip()
    return None if arg.startswith("?") else arg


def _generic_bases(name: str) -> list[str]:
    """``name`` and the JDK types it inherits methods from, nearest first."""
    via = _GENERIC_SUPERS.get(name)
    return [name, *sorted(JDK_SUPERS.get(name, ())), *([via, *sorted(JDK_SUPERS.get(via, ()))] if via else [])]
