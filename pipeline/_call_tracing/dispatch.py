"""Call tracing: dispatch."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.constants import BUILTIN_BLOCKLIST, MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline._call_tracing.bindings import _NOBODY_KNOWS, _PROTOCOL_CHECK, _with_first, _written
from pipeline._call_tracing.callee_syntax import _ordinary_guard_binding
from pipeline._call_tracing.imports import _library_type
from pipeline._call_tracing.model import _NO_NODE, _PARAM_TYPE_RE, _SURELY, logger
from pipeline._call_tracing.resolver import _ClassResolver
from pipeline._call_tracing.scope_syntax import _all_but_these, _build_edge_metadata, _is_builtin, _module_of, _named_first, _pack
from pipeline._call_tracing.type_text import _CALL_METHOD, _union_members
from pipeline._call_tracing.walk import _existing

if TYPE_CHECKING:
    from pipeline._call_tracing.imports import _ResolutionStats
    from pipeline._call_tracing.model import RawCall, _Called, _Exact


#: On a link until it goes into the graph: [class, [[class, member], ...]], see ``_MADE_UNLESS``.
_DISPATCH_IF = "dispatch_if"


def _on_class_object(call: RawCall, classes: _ClassResolver) -> bool:
    """Whether *call* names an attribute of a class object itself (``Box.size``, ``cls.size``), not of an instance."""
    if call.call_type != "attribute":
        return False
    if (hint := call.receiver_hint) is not None:
        return classes.is_class_object(hint, call.caller_file, call.enclosing_class_id, call.scope_hints)
    receiver = call.receiver or ""
    if receiver == "cls" and call.enclosing_class_id:
        return True
    return receiver.partition(".")[0] not in call.local_names and classes.class_object(receiver, call.caller_file) is not None


def _resolve_guarded(
    call: RawCall,
    classes: _ClassResolver,
    resolve: Callable[[RawCall], Edge | None],
) -> tuple[list[Edge | None], bool, RawCall | None, bool]:
    """When reaching values are incomplete, keep the ordinary analysis at the same call site."""
    classes.beside = set()
    if call.unread:
        return [], False, None, False
    found, uncertain = classes.ways.each(lambda: resolve(call))
    protocol = _PROTOCOL_CHECK in classes.beside
    classes.beside.discard(_PROTOCOL_CHECK)
    unknown = _NOBODY_KNOWS in classes.beside
    if not call.guarded or not (unknown or protocol):
        return found, uncertain, None, False
    negative = call.receiver_hint is not None and call.receiver_hint[0] == "not_instance"
    base = call.ordinary_hint
    guard, binds_receiver = _ordinary_guard_binding(*call.ordinary_guard_at) if call.ordinary_guard_at is not None else (None, False)
    if guard is not None and guard[0] == "not_instance":
        guard = _all_but_these(guard, base)
    if guard is not None:
        for kind, step in call.ordinary_guard_steps:
            guard = kind, _pack(guard) if kind in ("elem", "item_of") else f"{step}|{_pack(guard)}"
    ordinary_hint = guard or base
    if negative and call.receiver_hint is not None:
        exclusions = call.receiver_hint[1].partition("|")[0]
        if ordinary_hint is not None and ordinary_hint[0] == "not_instance":
            existing, _, value = ordinary_hint[1].partition("|")
            exclusions = ",".join(dict.fromkeys((*exclusions.split(","), *existing.split(","))))
            ordinary_hint = "not_instance", f"{exclusions}|{value}"
        else:
            ordinary_hint = _all_but_these(("not_instance", exclusions), ordinary_hint) or call.receiver_hint
    ordinary = replace(call, receiver_hint=ordinary_hint, guarded=guard is not None or negative)
    flow_types = classes.beside
    classes.beside = set()
    old, old_unsure = classes.ways.each(lambda: resolve(ordinary))
    classes.beside.discard(_PROTOCOL_CHECK)
    baseline = {edge.target_id for edge in old if edge is not None}
    baseline_types = classes.beside
    if not binds_receiver and not negative and guard is not None and guard[0] == "annotation":
        # A type of the value itself can still name implementations of a dynamic class check.
        # A check of a nominal builtin already determines the relevant class.
        members = _union_members(guard[1])
        if (protocol or not baseline or len(members) > 1) and any(
            type(_library_type(classes._outside_type(member, call.caller_file))) is not type for member in members
        ):
            plain = replace(call, receiver_hint=base, guarded=False)
            for edge in classes.ways.each(lambda: resolve(plain))[0]:
                if edge is not None and edge.target_id not in baseline:
                    found.append(edge)
    if baseline and all(edge is None or edge.target_id in baseline for edge in found):
        classes.beside = baseline_types
        return old, old_unsure, ordinary, True
    classes.beside |= flow_types
    # An ordinary check that did not give the call a target still participated in
    # the whole-value guesses. Only a proven exclusion narrows those guesses.
    guessed = ordinary if negative else replace(ordinary, guarded=False)
    return [*found, *old], True, guessed, bool(baseline)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _resolve_call(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    name_to_nodes: dict[str, list[Node]],
    graph: KnowledgeGraph,
    stats: _ResolutionStats,
    module_import_names: dict[str, frozenset[str]] | None = None,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Resolve a single call through the 4-tier cascade. First match wins."""
    stats.total += 1
    if call.text_methods and classes is not None:
        return _resolve_text_method(call, classes)
    if call.call_type in ("path", "named"):
        return _resolve_path(call, classes, stats)
    simple = call.call_type == "simple"
    # A bare name bound in the caller's own scope is that local binding, never a
    # module-level symbol; one bound by a local import is resolved only via imports.
    local = simple and call.call_name in call.local_names
    local_import = simple and call.call_name in call.local_imports

    # A simple call to the enclosing function's own name is recursion: it binds
    # to the caller itself. Stop here, so it never falls through to the fuzzy
    # tier (which would link an unrelated same-named function elsewhere). An import
    # in the function that takes the name is what the call runs instead.
    if simple and not local_import and same_file_index.get((call.caller_file, call.call_name)) == call.caller_node_id:
        stats.resolved += 1
        stats.self_calls += 1
        return None

    # A bare call to a nested def visible from here (own or an enclosing def's): that def's node.
    if simple and call.local_defs and call.call_name in call.local_defs:
        target = call.local_defs[call.call_name]
        stats.resolved += 1
        if target == call.caller_node_id:
            stats.self_calls += 1
            return None
        stats.same_file += 1
        return Edge(
            source_id=call.caller_node_id,
            target_id=target,
            type=EdgeType.CALLS,
            confidence=1.0,
            metadata=_build_edge_metadata(call, "same_file"),
        )

    # ``type(self)(...)``, ``self.__class__(...)``: a constructor call on the class of the object, the enclosing one or one below
    if call.call_type == "own_class":
        bound = call.local_names | call.local_imports | call.file_defs
        if not call.on_own or call.enclosing_class_id is None:  # another object, whose class is not known here
            return None
        if call.call_name in bound or import_name_index.get((call.caller_file, call.call_name)):  # another ``type``
            return None
        stats.resolved += 1
        stats.receiver_method += 1
        return Edge(
            source_id=call.caller_node_id,
            target_id=call.enclosing_class_id,
            type=EdgeType.CALLS,
            confidence=0.8,
            metadata=_build_edge_metadata(call, "receiver_method"),
        )

    # ``cls(...)`` in a classmethod (or ``__new__``): a constructor call on the enclosing class
    if simple and call.call_name == "cls" and call.enclosing_class_id:
        caller = graph.get_node(call.caller_node_id)
        if caller is not None and ("@classmethod" in (caller.decorators or []) or caller.name in ("__new__", "__init_subclass__")):
            stats.resolved += 1
            stats.receiver_method += 1
            return Edge(
                source_id=call.caller_node_id,
                target_id=call.enclosing_class_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata=_build_edge_metadata(call, "receiver_method"),
            )

    if local:
        stats.scope_bound += 1
        stats.skipped += 1
        return None

    # Tier 1: Same-file (confidence 1.0) -- simple calls only
    edge = None if local_import else _resolve_tier1(call, same_file_index, graph, classes)
    if edge is not None:
        stats.resolved += 1
        stats.same_file += 1
        return edge

    # Tier 2: Import-resolved (confidence 1.0)
    # ``x.m()`` where x is bound in the caller's scope is not the imported x
    receiver_local = call.call_type == "attribute" and (call.receiver or "").split(".", 1)[0] in call.local_names
    edge = None if receiver_local else _resolve_tier2(call, import_name_index, class_method_index, classes)
    if edge is not None:
        stats.resolved += 1
        stats.import_resolved += 1
        return edge

    # Tier 3: Receiver method (confidence 0.8)
    edge = _resolve_tier3(call, class_method_index, import_name_index, same_file_index, graph, classes)
    if edge is not None:
        stats.resolved += 1
        stats.receiver_method += 1
        return edge

    # Tier 4: Global fuzzy (confidence 0.5) -- simple calls only. A bare name the
    # file or function imports, that tiers 1-2 did not resolve, comes from outside
    # the repo: never match it by name.
    if simple and (local_import or call.call_name in (module_import_names or {}).get(call.caller_file, ())):
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    # ... nor a name the calling file defines itself in a scope the parser does not extract, or imports in another function
    own = classes is not None and classes.own_imports.has(call.caller_file, call.call_name)
    if simple and (call.call_name in call.file_defs or own):
        stats.scope_bound += 1
        stats.skipped += 1
        return None
    edge = _resolve_tier4(call, name_to_nodes)
    if edge is not None:
        stats.resolved += 1
        stats.global_fuzzy += 1
        return edge

    stats.skipped += 1
    logger.debug(
        "Unresolved call: %s (type=%s) in %s at line %d",
        call.call_name,
        call.call_type,
        call.caller_file,
        call.call_line,
    )
    return None


def _resolve_path(call: RawCall, classes: _ClassResolver | None, stats: _ResolutionStats) -> Edge | None:
    """What a path written as text names, or a name that an object's own method is given. It only may be used as one: nothing here says
    what is done with the text."""
    target = None
    if call.call_type == "named":
        if call.on_own and call.enclosing_class_id is not None and classes is not None:
            beside = classes.same_file.get((call.caller_file, call.call_name)) or ""  # a function beside a class that has none of the name
            target = classes.lookup(call.enclosing_class_id, call.call_name) or (
                beside if beside.endswith(f":{NodeKind.FUNCTION}") else None
            )
    elif call.receiver and classes is not None:
        target = classes.at_path(call.receiver)
    if target is None or target == call.caller_node_id:
        stats.skipped += 1
        return None
    stats.resolved += 1
    stats.import_resolved += 1
    return Edge(
        source_id=call.caller_node_id,
        target_id=target,
        type=EdgeType.REFERENCES,
        confidence=MAY_RUN,
        metadata=_build_edge_metadata(call, "import_resolved"),
    )


def _resolve_tier1(
    call: RawCall,
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
    classes: _ClassResolver | None,
) -> Edge | None:
    """Tier 1: Same-file resolution (confidence 1.0). Simple calls only. A class body's own statements see the classes
    it holds first (``class Manager: ...`` then ``objects = Manager()``)."""
    if call.call_type != "simple":
        return None
    body, _, kind = call.caller_node_id.rpartition(":")
    held = f"{body}.{call.call_name}:{kind}" if kind == NodeKind.CLASS else None
    target_id = _existing(graph, held) or same_file_index.get((call.caller_file, call.call_name))
    if target_id is None and classes is not None:
        target_id = classes.constant(call.caller_file, call.call_name)
    if target_id is None:
        return None
    # Don't create self-referential edges
    if target_id == call.caller_node_id:
        return None
    return Edge(
        source_id=call.caller_node_id,
        target_id=target_id,
        type=EdgeType.CALLS,
        confidence=1.0,
        metadata=_build_edge_metadata(call, "same_file"),
    )


def _resolve_tier2(
    call: RawCall,
    import_name_index: Mapping[tuple[str, str], str],
    class_method_index: dict[tuple[str, str], str],
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Tier 2: Import-resolved (confidence 1.0)."""
    if call.call_type == "simple":
        target_id = import_name_index.get((call.caller_file, call.call_name))
        if target_id is None and classes is not None:
            target_id = classes.star_member(call.caller_file, call.call_name)
        if target_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=target_id,
                type=EdgeType.CALLS,
                confidence=1.0,
                metadata=_build_edge_metadata(call, "import_resolved"),
            )

    # For attribute calls: receiver.method() where receiver is an imported name
    if call.call_type == "attribute" and call.receiver:
        target_id = import_name_index.get((call.caller_file, call.receiver))
        if target_id is None and classes is not None:
            target_id = classes.star_member(call.caller_file, call.receiver)
        if classes is not None:
            named = classes.behind(target_id or classes.constant(call.caller_file, call.receiver))
            target_id = named or classes.module_of(call.receiver, call.caller_file)
        if target_id is not None:
            # The import resolves to a class -- look up the method on it -- or to a
            # module: a name it defines at top level, else one it imports (re-export).
            method_id = class_method_index.get((target_id, call.call_name))
            if method_id is None and classes is not None:
                method_id = classes.module_member(target_id, call.call_name)
            if method_id is not None:
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=1.0,
                    metadata=_build_edge_metadata(call, "import_resolved"),
                )

    return None


def _resolve_tier3(
    call: RawCall,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
    classes: _ClassResolver | None = None,
) -> Edge | None:
    """Tier 3: Receiver method resolution (confidence 0.8)."""
    if classes is None:
        classes = _ClassResolver(graph, import_name_index, same_file_index, class_method_index)

    # self.method() / cls.method() -- the enclosing class or its bases
    is_cls = call.call_type == "attribute" and call.receiver == "cls" and call.receiver_hint is None
    if (call.call_type == "self_method" or is_cls) and call.enclosing_class_id:
        guarded = call.receiver_hint if call.call_type == "self_method" else None  # ``isinstance(self, C)``: C's method first
        named = classes.from_hint(guarded, call.caller_file, call.enclosing_class_id, call.scope_hints) if guarded is not None else None
        named_first = named is not None and classes._is_subclass(named, call.enclosing_class_id)
        seen = [(owner, classes.lookup(owner, call.call_name)) for owner in (named, call.enclosing_class_id) if owner is not None]
        found = [(owner, method_id) for owner, method_id in seen if method_id is not None]
        if found:  # a C that is no subclass: a class with both as bases runs that of the base it names first
            either = not named_first and len({method_id for _, method_id in found}) > 1
            owner, method_id = classes.ways.take(found, unsure=True) if either else found[0]
            return Edge(
                source_id=call.caller_node_id,
                target_id=method_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata={**_build_edge_metadata(call, "receiver_method"), "dispatch_from": owner},
            )

    # super().method() -- the bases of the enclosing class
    if call.call_type == "super_method" and call.enclosing_class_id:
        method_id = classes.lookup_bases(call.enclosing_class_id, call.call_name)
        if method_id is not None:
            return Edge(
                source_id=call.caller_node_id,
                target_id=method_id,
                type=EdgeType.CALLS,
                confidence=0.8,
                metadata=_build_edge_metadata(call, "receiver_method"),
            )

    # self.client.method() -- resolve self.client's type, then look up method
    if call.call_type == "self_attr_method" and call.enclosing_class_id and call.attr_chain:
        attr_name = call.attr_chain[0]  # "client"
        method_name = call.attr_chain[1]  # "method"

        resolved_class_id = classes.attr_type(call.enclosing_class_id, attr_name) or _resolve_self_attr_type(
            call.enclosing_class_id,
            attr_name,
            class_method_index,
            import_name_index,
            same_file_index,
            graph,
        )
        if resolved_class_id is not None:
            method_id = classes.lookup(resolved_class_id, method_name)
            if method_id is not None:
                meta = _build_edge_metadata(call, "receiver_method")
                _mark_declared(meta, resolved_class_id, classes.exact_attr(call.enclosing_class_id, attr_name, None))
                return Edge(
                    source_id=call.caller_node_id,
                    target_id=method_id,
                    type=EdgeType.CALLS,
                    confidence=0.8,
                    metadata=meta,
                )

    # x.method() where x has a known type: from the caller's scope, or from the module an imported x comes from
    typed = classes.ways.once(call, lambda: _receiver_type(call, classes)) if call.call_type == "attribute" else None
    method_id = classes.lookup(typed[0], call.call_name) if typed is not None else None
    if typed is None or method_id is None:
        return None
    meta = _build_edge_metadata(call, "receiver_method")
    _mark_declared(meta, *typed)
    return Edge(source_id=call.caller_node_id, target_id=method_id, type=EdgeType.CALLS, confidence=0.8, metadata=meta)


def _resolve_text_method(call: RawCall, classes: _ClassResolver) -> Edge | None:
    typed = classes.ways.once(call, lambda: _receiver_type(call, classes, class_objects=False))
    if typed is None or _on_class_object(call, classes):
        return None
    owner, exact = typed
    target = _text_target(owner, call.text_methods, classes)
    if target is None:
        if exact is None:
            meta = _build_edge_metadata(call, "text_protocol")
            meta["text_hooks"] = list(call.text_methods)
            key = (call.caller_node_id, owner, call.call_line, call.call_at, call.text_methods)
            classes.open_text_calls[key] = (call.caller_node_id, owner, meta)
        return None
    name = target.rsplit(":", 2)[1].rsplit(".", 1)[-1]
    made = replace(call, call_name=name, arg_count=int(name == "__format__"))
    meta = _build_edge_metadata(made, "text_protocol")
    if exact is None:
        meta["dispatch_from"] = owner
        meta["text_hooks"] = list(call.text_methods)
    return Edge(call.caller_node_id, target, EdgeType.CALLS, 0.8, meta)


def _text_target(owner: str, hooks: Sequence[str], classes: _ClassResolver) -> str | None:
    for name in hooks:
        target = classes.lookup(owner, name)
        method = classes.graph.get_node(target) if target is not None else None
        declared = classes._class_around(method) if method is not None else None
        for cid in classes.lineage(owner):
            if cid == declared:
                return target
            cls = classes.graph.get_node(cid)
            if cls is not None and classes._binds(cls, name):
                return None
            if method is None and len(hooks) > 1 and not _text_inherits_default(cid, name, classes):
                return None
    return None


def _text_inherits_default(class_id: str, hook: str, classes: _ClassResolver) -> bool:
    """An unknown base may implement the hook. Built-in exceptions use object's empty-format fallback."""
    bases = classes._bases(class_id)
    if all(None not in options for options, _ in bases):
        return True
    cls = classes.graph.get_node(class_id)
    statement = classes.statement(cls) if cls is not None else None
    if hook != "__format__" or cls is None or statement is None:
        return False
    names = [name for name in (cls.metadata or {}).get("base_classes", ()) if "=" not in name]
    for name, (options, unsure) in zip(names, bases, strict=True):
        if None not in options:
            continue
        builtin = getattr(builtins, name, None)
        if (
            unsure
            or not isinstance(builtin, type)
            or not issubclass(builtin, BaseException)
            or builtin.__format__ is not object.__format__
            or not _is_builtin(_module_of(statement), name, reads=True)
        ):
            return False
    return True


def _mark_declared(meta: dict[str, Any], class_id: str, exact: _Exact) -> None:
    """Say on a link that its receiver is declared to be of the class, or that it is so if a subclass has a member of its own."""
    if exact is None:
        meta["dispatch_from"] = class_id
    elif exact:
        meta[_DISPATCH_IF] = [class_id, sorted(map(list, exact))]


def _call_of_a_value(call: RawCall, classes: _ClassResolver, *, by_type: bool = False) -> Edge | None:
    """A call of no function's or method's name: of an object (``fail = Fail()``, then ``fail()`` runs ``Fail.__call__``),
    or of a class that a parameter, a variable or an attribute holds (``kind: type[Cart]``, then ``kind()``), or that is
    nested in the object's class (``self.Item()``). ``by_type``: the ``__call__`` of the type that is written for the value."""
    if call.call_type == "simple":
        found = _value_called(call, classes, by_type=by_type)
    else:
        owner = _owner_of_called(call, classes)
        own = call.call_type == "self_method"
        found = classes.called_attribute(owner[0], call.call_name, owner[1], own=own, by_type=by_type) if owner is not None else None
        if found is None and owner is None and call.call_type == "attribute" and call.receiver not in call.local_names:
            found = classes.called_module_value(call.caller_file, f"{call.receiver}.{call.call_name}", by_type=by_type)
    if found is None or found[0] in (call.caller_node_id, _NO_NODE) or (by_type and not found[0].endswith(_CALL_METHOD)):
        return None
    target, cls, exact = found
    meta = _build_edge_metadata(call, "receiver_method")
    if cls is not None:
        _mark_declared(meta, cls, exact)
    return Edge(source_id=call.caller_node_id, target_id=target, type=EdgeType.CALLS, confidence=0.8, metadata=meta)


def _is_given(edge: Edge) -> bool:
    """Whether a call runs a def that something gave back, and no method of an object."""
    meta = edge.metadata or {}
    return meta.get("resolution_tier") == "receiver_method" and edge.target_id.endswith(f":{NodeKind.FUNCTION}")


def _value_called(call: RawCall, classes: _ClassResolver, *, by_type: bool) -> _Called | None:
    """``f()``: what the value of f runs, as the caller's scope types it, else the module that f is imported from; ``make()()``:
    what the value that make gives runs."""
    hint = call.receiver_hint or (call.scope_hints or {}).get(call.call_name)
    if hint is not None:
        head = _named_first(hint)
        if (
            hint[0] == "item_of"
            and head in call.local_names - call.local_imports
            and head not in (call.scope_hints or {})
            and head not in ("self", "cls")
        ):
            return None
        return classes.called_value(hint, call.caller_file, call.enclosing_class_id, call.scope_hints, by_type=by_type)
    if call.call_name in call.local_names or call.call_name in (call.local_defs or {}):
        return None
    return classes.called_module_value(call.caller_file, call.call_name, by_type=by_type)


def _owner_of_called(call: RawCall, classes: _ClassResolver) -> tuple[str, _Exact] | None:
    """The class of ``x`` in ``x.f()``, and ``exact`` of it."""
    if call.call_type == "self_method" or (call.receiver == "cls" and call.receiver_hint is None):
        return (call.enclosing_class_id, None) if call.enclosing_class_id is not None else None
    if call.call_type == "self_attr_method" and call.enclosing_class_id and call.attr_chain:
        cls = classes.attr_type(call.enclosing_class_id, call.attr_chain[0])
        return (cls, classes.exact_attr(call.enclosing_class_id, call.attr_chain[0], None)) if cls is not None else None
    return classes.ways.once(call, lambda: _receiver_type(call, classes)) if call.call_type == "attribute" else None


def _by_default(call: RawCall, classes: _ClassResolver, given: tuple[str, str]) -> tuple[str, _Exact] | None:
    """As ``_receiver_type`` for a parameter that may be what its default names, read where the ``def`` stands. Possible, never certain: a
    caller can hand in another."""
    scope = classes.module_hints(call.caller_file)
    cls = classes.from_hint(given, call.caller_file, None, scope)
    if cls is None and (name := _written(given)) is not None:  # ``main=views.MAIN``
        value = classes.imported_value(call.caller_file, name)
        cls = value[0] if value is not None else None
    cls = classes.ways.take([cls, None], unsure=True) if cls is not None else None
    return (cls, classes.exact(given, call.caller_file, None, scope)) if cls is not None else None


def _receiver_type(call: RawCall, classes: _ClassResolver, *, class_objects: bool = True) -> tuple[str, _Exact] | None:
    """The class of ``x`` in ``x.m()``, and whether it is of just that class (``exact``; else a subclass may run instead). A hint
    of the caller's scope types x; else an x the caller does not bind itself is a class object
    (``Cart.empty()``: exactly that class), or an imported value (``from m import x``, ``m.x``) of the type m's module
    scope gives it."""
    hint = call.receiver_hint
    head = _named_first(hint) if hint else (call.receiver or "").partition(".")[0]
    if head is not None and head in call.defaults and head not in (call.scope_hints or {}):
        return _by_default(call, classes, _with_first(hint or _with_first(("name", ""), call.receiver or ""), call.defaults[head]))
    if hint and head in call.local_names - call.local_imports and head not in (call.scope_hints or {}) and head not in ("self", "cls"):
        if call.guarded:
            classes._undecided()
        return None  # ``views.View()`` where ``views`` is a parameter, not the module that the file imports
    cls = classes.from_hint(hint, call.caller_file, call.enclosing_class_id, call.scope_hints) if hint else None
    if cls is not None and hint is not None:
        return cls, classes.exact(hint, call.caller_file, call.enclosing_class_id, call.scope_hints)
    if call.guarded and hint is not None and hint[0] not in ("not_instance", "checked_class"):
        if classes._builtin_type(hint, call.caller_file, call.enclosing_class_id, call.scope_hints, 0) is None:
            classes._undecided()
    receiver = call.receiver or ""
    if receiver.partition(".")[0] in call.local_names:
        return None
    named = classes.class_object(receiver, call.caller_file) if class_objects else None
    return (named, _SURELY) if named is not None else classes.imported_value(call.caller_file, receiver)


def _resolve_self_attr_type(
    class_node_id: str,
    attr_name: str,
    class_method_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
    graph: KnowledgeGraph,
) -> str | None:
    """Resolve self.attr to the class node ID of the attribute's type.

    Strategy:
    1. Find __init__ method on the class
    2. Parse __init__ parameters for type annotations (e.g., client: SomeClient)
    3. Check class-level type annotations in the class body
    4. Resolve the type name to a class node via import/same-file index
    """
    # Extract file_path from class_node_id
    parts = class_node_id.rsplit(":", 2)
    if len(parts) < 3:
        return None
    file_path = parts[0]

    # Step 1: Look for __init__ and parse parameter types
    init_id = class_method_index.get((class_node_id, "__init__"))
    if init_id:
        init_node = graph.get_node(init_id)
        if init_node and init_node.parameters:
            type_name = _extract_param_type(init_node.parameters, attr_name)
            if type_name:
                resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
                if resolved:
                    return resolved

    # Step 2: Check class body for type annotations
    class_node = graph.get_node(class_node_id)
    if class_node and class_node.metadata:
        fields = class_node.metadata.get("fields")
        if isinstance(fields, dict) and attr_name in fields:
            type_name = fields[attr_name]
            resolved = _resolve_type_name(type_name, file_path, import_name_index, same_file_index)
            if resolved:
                return resolved

    logger.debug("Could not resolve self.%s type in class %s", attr_name, class_node_id)
    return None


def _extract_param_type(parameters: str, param_name: str) -> str | None:
    """Extract type annotation for a parameter from a parameter string.

    Parameters string example: "(self, client: SomeClient, timeout: int = 30)"
    """
    for match in _PARAM_TYPE_RE.finditer(parameters):
        if match.group(1) == param_name:
            return match.group(2)
    return None


def _resolve_type_name(
    type_name: str,
    file_path: str,
    import_name_index: Mapping[tuple[str, str], str],
    same_file_index: dict[tuple[str, str], str],
) -> str | None:
    """Resolve a type name to a class node ID."""
    # Check import index first (most common case)
    target_id = import_name_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    # Check same-file index
    target_id = same_file_index.get((file_path, type_name))
    if target_id is not None:
        return target_id

    return None


def _resolve_tier4(
    call: RawCall,
    name_to_nodes: dict[str, list[Node]],
) -> Edge | None:
    """Tier 4: Global fuzzy match (confidence 0.5). Simple calls only."""
    if call.call_type != "simple":
        return None

    # Blocklist check -- only applies to tier 4
    if call.call_name in BUILTIN_BLOCKLIST:
        return None

    candidates = name_to_nodes.get(call.call_name)
    if not candidates:
        return None

    # Filter out self-references
    candidates = [c for c in candidates if c.id != call.caller_node_id]
    if not candidates:
        return None

    if len(candidates) == 1:
        return Edge(
            source_id=call.caller_node_id,
            target_id=candidates[0].id,
            type=EdgeType.CALLS,
            confidence=0.5,
            metadata=_build_edge_metadata(call, "global_fuzzy"),
        )

    # Multiple candidates: pick closest by directory distance
    scored = sorted(candidates, key=lambda c: _directory_distance(call.caller_file, c.file_path))

    # If the top two have the same distance, it's ambiguous -- skip
    if len(scored) >= 2 and _directory_distance(call.caller_file, scored[0].file_path) == _directory_distance(
        call.caller_file, scored[1].file_path
    ):
        logger.debug(
            "Ambiguous global fuzzy match for '%s' in %s -- skipping",
            call.call_name,
            call.caller_file,
        )
        return None

    return Edge(
        source_id=call.caller_node_id,
        target_id=scored[0].id,
        type=EdgeType.CALLS,
        confidence=0.5,
        metadata=_build_edge_metadata(call, "global_fuzzy"),
    )


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _directory_distance(file_a: str, file_b: str) -> int:
    """Count non-shared path components between two file paths.

    Lower = closer. Same directory = 0.
    """
    parts_a = Path(file_a).parent.parts
    parts_b = Path(file_b).parent.parts
    shared = 0
    for a, b in zip(parts_a, parts_b):
        if a == b:
            shared += 1
        else:
            break
    return (len(parts_a) - shared) + (len(parts_b) - shared)
