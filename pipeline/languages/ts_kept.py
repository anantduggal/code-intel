"""Values that Vue and Svelte keep for a component, ``const shop = ref(new Shop())`` and ``let shop = $state(new Shop())``: what is in them.

https://vuejs.org/api/reactivity-core.html, https://svelte.dev/docs/svelte/what-are-runes, https://svelte.dev/docs/svelte/stores
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pipeline.ts_scopes import FUNCTIONS, member_key

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import _Walker

_VUE = frozenset({"vue", "@vue/reactivity", "@vue/runtime-core", "@vue/composition-api", "#imports"})
_BOXES = frozenset({"ref", "shallowRef", "toRef"})  # what they are given is their ``value``
_MACROS = frozenset({"defineProps", "withDefaults"})  # Vue has them in ``<script setup>`` without an import
_SAME = frozenset({"reactive", "shallowReactive", "readonly", "shallowReadonly", "toRaw", "markRaw"})
_OPENS = frozenset({"unref", "toValue"})
_STORES = frozenset({"writable", "readable"})
PACKAGES = _VUE | {"svelte/store"}  # of which this module knows what some functions give
_RUNES = frozenset({"$state", "$state.raw", "$state.snapshot", "$derived", "$bindable"})
_NAMES = _MACROS | _BOXES | _SAME | _OPENS | _STORES | _RUNES | {"computed", "derived", "$derived.by"}


def kept(walker: _Walker, call: Any, fn: Any, args: list[Any]) -> Any:
    """What one of these calls gives; None for any other call."""
    name = fn.text.decode("utf-8", errors="replace") if fn.type in ("identifier", "member_expression") else ""
    if name not in _NAMES:
        return None
    if name.startswith("$"):
        if not is_svelte(walker.m.path) or walker.lookup(name.split(".")[0]) is not None:
            return None
        return _given_back(walker, args) if name == "$derived.by" else _given(walker, call, args)
    if name in _MACROS:
        return _properties(walker, call, name, args) if walker.m.path.endswith(".vue") else None
    made = walker.infer(fn)
    package = made[1] if made is not None and made[0] == "package" else ""
    if package == "svelte/store" and name in _STORES:
        given = _given(walker, call, args)
        # in JavaScript whoever has the store can put anything there, with ``x.set(...)`` or ``$x = ...``
        return _box(walker, call, "store", given if walker.m.typed or name == "readable" else walker.or_another(given))
    if package not in _VUE:
        return None
    if name == "computed":
        return _box(walker, call, "ref", _given_back(walker, args) or _written(walker, call))
    given = _given(walker, call, args)
    if name == "toRef" and len(args) > 1:
        given = walker.member_ty(given, member_key(args[1])) if args[1].type == "string" else None
    if not walker.m.typed and name in _BOXES:  # in JavaScript another file can put anything there
        given = walker.or_another(given)
    elif not walker.m.typed and name in _SAME and given is not None and given[0] == "obj":
        given = (
            *given[:2],
            {key: walker.or_another(held) if isinstance(held, tuple) else held for key, held in given[2].items()},
            *given[3:],
        )
    return _box(walker, call, "ref", given) if name in _BOXES else opened(given) if name in _OPENS else given if name in _SAME else None


def _properties(walker: _Walker, call: Any, name: str, args: list[Any]) -> Any:
    """``defineProps<{ shop: Shop }>()`` and ``defineProps({ shop: Object as PropType<Shop> })``."""
    if name == "withDefaults" or not args or args[0].type != "object":
        return _given(walker, call, args)
    return ("obj", ("props", walker.m.path, call.start_byte), {key: of_a_property(walker, value) for key, value in pairs(args[0])})


def given_to(walker: _Walker) -> Any:
    """What the component is given, by its ``defineProps``: the markup names its members without a word before them."""
    for statement in walker.m.tree.root_node.named_children:
        whole = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
        for each in (
            [whole]
            if whole is not None
            else [d.child_by_field_name("value") for d in statement.named_children if d.type == "variable_declarator"]
        ):
            fn = each.child_by_field_name("function") if each is not None and each.type == "call_expression" else None
            if fn is not None and fn.text in (b"defineProps", b"withDefaults"):
                return walker.infer(each)
    return None


def of_store(ty: Any) -> Any:
    """What ``$x`` is for a store of this type. Of one that is made by hand, ``{ subscribe, total() {} }``, nobody knows it."""
    return opened(ty, "store") if ty is not None and ty[0] == "obj" and ty[1][0] == "store" else None


def opened(ty: Any, of: str = "ref") -> Any:
    """What is in a ``ref``: in the markup, and in what ``setup`` gives back, its name means that. Any other type as it is."""
    return ty[2].get("value") if ty is not None and ty[0] == "obj" and ty[1][0] == of else ty


def is_svelte(path: str) -> bool:
    return path.endswith((".svelte", ".svelte.ts", ".svelte.js"))


def _box(walker: _Walker, call: Any, kind: str, ty: Any) -> Any:
    return ("obj", (kind, walker.m.path, call.start_byte), {"value": ty})


def _given(walker: _Walker, call: Any, args: list[Any]) -> Any:
    """The type that is written, ``ref<Shop | Cart>(new Shop())``, also where nobody can read it: the first value is one of several then.
    Only where none is written is it that of the value."""
    if call.child_by_field_name("type_arguments") is not None:
        return _written(walker, call)
    return walker.infer(args[0]) if args else None


def _written(walker: _Walker, call: Any) -> Any:
    """``ref<Shop | null>(null)``."""
    types = call.child_by_field_name("type_arguments")
    return walker.tr.ty_from_annotation(walker.m, types.named_children[0]) if types is not None and types.named_children else None


def _given_back(walker: _Walker, args: list[Any]) -> Any:
    """What the function gives back that is given: ``computed(() => load()[0])``, ``computed({ get: () => ... })``."""
    function = args[0] if args else None
    if function is not None and function.type == "object":
        function = dict(pairs(function)).get("get")
    return walker.given_back(function) if function is not None and function.type in FUNCTIONS else None


def pairs(written: Any) -> list[tuple[str, Any]]:
    """The members of an object with a name: ``name: value``, ``name`` and ``name() {...}``."""
    found = []
    for part in written.named_children if written is not None and written.type == "object" else ():
        key = part if part.type == "shorthand_property_identifier" else part.child_by_field_name("key") or part.child_by_field_name("name")
        value = part.child_by_field_name("value") if part.type == "pair" else part
        if key is not None and key.type != "computed_property_name" and value is not None and part.type != "comment":
            found.append((member_key(key), value))
    return found


def of_a_property(walker: _Walker, value: Any) -> Any:
    """The type of ``Object as PropType<Shop>``, also as the ``type`` of ``{ type: ..., required: true }``, and of a class that stands there."""
    value = dict(pairs(value)).get("type", value) if value.type == "object" else value
    if value.type == "as_expression":
        written = value.named_children[-1]
        given = written.child_by_field_name("type_arguments") if written.type == "generic_type" else None
        return walker.tr.ty_from_annotation(walker.m, given.named_children[0]) if given is not None and given.named_children else None
    made = walker.class_value(value) if value.type == "identifier" else None
    return ("class", made) if made is not None else None
