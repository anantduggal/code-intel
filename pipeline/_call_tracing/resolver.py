"""Call tracing: resolver."""

from __future__ import annotations

import functools
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline._call_tracing import resolver_names, resolver_returns, resolver_types, resolver_values
from pipeline._call_tracing.bindings import _NOBODY_KNOWS
from pipeline._call_tracing.imports import _NONE_OF_ITS_OWN, _Imports, _OwnImports, _Ways
from pipeline._call_tracing.scope_syntax import _CHAIN_HOWS
from pipeline._call_tracing.type_text import _DEEP, _Asked, _First
from pipeline.import_resolver import ModuleFiles
from pipeline.module_scope import Binders, ModuleScope
from pipeline.py_imports import PyImport

if TYPE_CHECKING:
    from pipeline._call_tracing.callee_syntax import _Alias
    from pipeline._call_tracing.model import _T, RawCall, _Exact, _Kept


class _ClassResolver:
    """Resolve type text to class node ids and look methods up through base classes."""

    def __init__(
        self,
        graph: KnowledgeGraph,
        import_name_index: Mapping[tuple[str, str], str],
        same_file_index: dict[tuple[str, str], str],
        class_method_index: dict[tuple[str, str], str],
        repo_path: Path | None = None,
    ) -> None:
        self.graph = graph
        self.ways = _Ways()
        self.imports = _Imports(
            import_name_index,
            {
                (n.file_path, name): found
                for n in graph.iter_nodes()
                if n.kind == NodeKind.FILE
                for name, found in ((n.metadata or {}).get("import_choices") or {}).items()
            },
            self.ways,
            self._undecided,
            {(n.file_path, n.name): n.id for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT and (n.metadata or {}).get("imported")},
        )
        self.own_imports = _OwnImports(graph)
        self.same_file = same_file_index
        self.methods = class_method_index
        self.fields: dict[tuple[str, str], str] = {}  # (class, name) -> its field, see ``_FieldUses``
        self.repo_path = repo_path  # module type aliases are read from source: None, none are expanded
        # The type sources of the file whose call is being resolved (trace_calls sets it): every file whose
        # declarations the resolution reads, so an incremental build re-traces the caller when one changes.
        self.reads: set[str] | None = None
        self.open_text_calls: dict[tuple[object, ...], tuple[str, str, dict[str, object]]] = {}
        self.names_of_variables: frozenset[str] = frozenset()  # what files call the variables of modules (``_VariableUses``)
        self.beside: set[str] = set()  # types that are no project class and that a value on the way to the answer may be of, too
        # Each answer is cached as all it may be, with the files read to work it out (see _memo).
        self._method_cache: dict[tuple[str, str], _Kept] = {}
        self._bound_cache: dict[str, tuple[frozenset[str], list[Any]]] = {}
        self._attr_cache: dict[tuple[str, str], _Kept] = {}
        self._way: list[_Asked] = []  # the answers that are worked out one inside another, from the one that nobody else waits for
        self._working: set[tuple[int, object]] = set()  # the answers being worked out (_memo)
        self._looped: set[tuple[int, object]] = set()  # those of them that the work in progress came back to
        self._open: dict[tuple[int, object], tuple[_Kept, set[tuple[int, object]]]] = {}  # answers that wait for one of them
        self._bases_cache: dict[str, _Kept] = {}
        self._order_cache: dict[str, _Kept] = {}
        self._type_cache: dict[tuple[str, str], _Kept] = {}
        self._steps: dict[tuple[Any, ...], _Kept] = {}  # of the chains in the file that is read now, see ``_step``
        self._scopes: dict[int, dict[str, tuple[str, str]] | None] = {}
        self._alias_cache: dict[str, dict[str, str]] = {}
        self._variable_types: dict[str, dict[str, tuple[list[SyntaxNode], bool]]] = {}
        self._module_names: dict[str, dict[str, _Alias]] = {}
        self._behind_cache: dict[str, _Kept] = {}
        self._alias_values: dict[str, dict[str, tuple[list[RawCall], list[str]]]] = {}
        self._alias_uses: dict[tuple[str, str], tuple[list[RawCall], frozenset[str]]] = {}
        self._module_scopes: dict[str, ModuleScope | None] = {}
        self._hints_cache: dict[str, dict[str, tuple[str, str]]] = {}
        self._defs_cache: dict[str, dict[int, Any]] = {}
        self._overloads: dict[str, set[tuple[int, str]]] = {}
        self._type_variables_of: dict[str, dict[str, tuple[str, ...]]] = {}
        self._assigned_cache: dict[str, dict[str, tuple[str, str]]] = {}
        self._returned_cache: dict[tuple[str, str | None], _Kept] = {}
        self._given_defs: dict[tuple[str, str | None], _Kept] = {}
        self._around_defs: dict[tuple[str, int], tuple[dict[str, tuple[str, str]], frozenset[str]]] = {}
        self._yielded_cache: dict[tuple[str, str | None], _Kept] = {}
        self._handed_on_cache: dict[str, _Kept] = {}
        self._recursive_decorator_cache: dict[tuple[str, bool], _Kept] = {}
        self._recursive_decorator_defs: dict[str, dict[tuple[int, str], list[SyntaxNode]]] = {}
        self._decorator_statement_index: dict[SyntaxNode, list[SyntaxNode]] = {}
        self._decoration_sites: dict[SyntaxNode, dict[str, list[SyntaxNode]]] = {}
        self._exact_cache: dict[tuple[str, str | None, _Exact], _Kept] = {}
        self._imports_by_file: dict[str, list[Edge]] | None = None
        self._import_names: dict[str, frozenset[str]] = {}
        self._naming: dict[str, dict[str, list[tuple[PyImport, str]]]] = {}  # file -> what its imports call something, see ``_naming_it``
        self._typing_names: dict[tuple[str, str], str | None] = {}
        self._class_heads: dict[str, str] = {}
        self._return_types: dict[str, _Kept] = {}
        self._star_cache: dict[tuple[str, str], _Kept] = {}
        self._ways_cache: dict[tuple[str, str], _Kept] = {}
        self._binders: dict[str, Binders | None] = {}  # by file, None for one that cannot be read

    @functools.cached_property
    def _module_files(self) -> ModuleFiles:
        return ModuleFiles(self.graph, self.repo_path or Path())

    def _note(self, path: str) -> None:
        """The declarations in ``path`` are being read: a type source of the call being resolved."""
        if self.reads is not None:
            self.reads.add(path)

    def _memo(self, cache: dict[Any, _Kept], key: Any, pending: Any, work: Callable[..., Any], *args: Any) -> Any:
        """``work(*args)``, worked out once per ``key``: all it may be, of which this run takes one (``_Ways``). The files it
        read are kept with the answer and noted again on every use, so each caller records them although the answer comes
        from the cache. ``pending`` answers a cycle back to ``key`` while it is worked out. What was worked out with such an
        answer to another key is kept only until that key has its own (``_open``)."""
        own = self.imports.own
        if cache is self._type_cache and own.file_path == key[1]:
            key = (*key, own.scope)
        elif cache is not self._type_cache:  # a fact about a class or a function, whoever asks for it
            self.imports.own = _NONE_OF_ITS_OWN
        try:
            return self._worked_out(cache, key, pending, work, *args)
        finally:
            self.imports.own = own

    def _worked_out(
        self, cache: dict[Any, _Kept], key: Any, pending: Any, work: Callable[..., Any], *args: Any, asked: object = None
    ) -> Any:
        """``asked``: what makes it the same question to a run (``_Ways.same``), where that is less than ``key``."""
        this = (id(cache), key)
        hit = cache.get(key)
        if hit is None and this in self._working:
            self._looped.add(this)
            return pending
        if hit is None and this in self._open:
            hit, looped = self._open[this]
            self._looped |= looped
        elif hit is None:
            one = _Asked(this, cache, key, self.imports.own, functools.partial(work, *args))
            hit = self._work_out(one, len(self._open)) if self._way else self._from_the_ground(one)
        if self.reads is not None:
            self.reads |= hit[2]
        self.beside |= hit[3]
        return self.ways.same(asked or this, hit[0], hit[1])

    def _from_the_ground(self, asked: _Asked) -> _Kept:
        """An answer that no other one waits for. What it needs is worked out inside it, and so on, ``_DEEP`` answers deep. Behind that one of
        them is worked out by itself first, from here as well, and kept, and then who needs it is begun again. So a row of functions that each give
        back what the next one gives takes no more of Python's stack however long it is."""
        own, waiting = self.imports.own, [(asked, len(self._open))]
        try:
            while True:
                asked, opened = waiting[-1]
                before, looped = len(self._open), set(self._looped)
                self.imports.own = asked.own
                try:
                    hit = self._work_out(asked, opened)
                except _First as first:
                    for each in list(self._open)[before:]:  # waits for what nobody works out any more
                        del self._open[each]
                    waiting.append((first.asked, before))
                    self._working.update(each.this for each, _ in waiting[:-1])  # who comes back to one of them has come round
                else:
                    waiting.pop()
                    if not waiting:
                        return hit
                self._looped = looped
        finally:
            self._working.difference_update(each.this for each, _ in waiting)
            self.imports.own = own

    def _work_out(self, asked: _Asked, opened: int) -> _Kept:
        """``opened``: how many answers were waiting for another one when this was asked for."""
        if len(self._way) >= _DEEP:
            # a step of a chain is one of a scope that is made anew when its function is begun again
            first = next((each for each in self._way[_DEEP // 2 :] if each.cache is not self._steps), None)
            if first is not None:
                raise _First(first)
        this = asked.this
        self._way.append(asked)
        self._working.add(this)
        outer, self.reads = self.reads, set()
        outer_beside, self.beside = self.beside, set()
        try:
            (found, unsure), looped = self._looping(asked.work)
        finally:
            read, self.reads = self.reads, outer
            beside, self.beside = self.beside, outer_beside
            self._working.discard(this)
            self._way.pop()
        self._looped.discard(this)
        looped.discard(this)
        hit = (found, unsure, frozenset(read), frozenset(beside))
        since = list(self._open)[opened:]  # worked out on the way here
        if not looped:
            asked.cache[asked.key] = hit
            for other in since:
                del self._open[other]
        else:
            self._open[this] = (hit, looped)
            for other in since:
                (values, _, files, types), waiting = self._open[other]
                if this in waiting:  # ``this`` may give it more than it had: what it has is not certain to be all
                    self._open[other] = ((values, True, files, types), waiting - {this} | looped)
        return hit

    def _looping(self, work: Callable[[], _T]) -> tuple[tuple[list[_T], bool], set[tuple[int, object]]]:
        """All that ``work()`` may give (``_Ways.answers``), and the unfinished answers it came back to."""
        outer, self._looped = self._looped, set()
        try:
            return self.ways.each(work), self._looped
        finally:
            self._looped = outer | self._looped

    def _the_one(self, parts: Iterable[Callable[[], str | None]]) -> str | None:
        """The one class that all ``parts`` give, or that all they give are, too (``base or Default()``). When they differ, or a
        name with several choices has a part in it, each class that one of them gives is possible. A part that only leads back
        to the value asked for (``self.x = other.x``) gives nothing new."""
        found, unsure, read, beside = self.ways.again(lambda: self._all_of(parts))
        if self.reads is not None:
            self.reads |= read
        self.beside |= beside
        return self.ways.take(found, unsure)

    def _all_of(self, parts: Iterable[Callable[[], str | None]]) -> _Kept:
        """All that ``_the_one`` may be."""
        outer, self.reads = self.reads, set()
        outer_beside, self.beside = self.beside, set()
        found: list[tuple[list[str | None], bool]] = []
        try:
            for part in parts:
                (values, unsure), looped = self._looping(part)
                found.append(([v for v in values if v is not None] if looped else values, unsure))
            given = list(dict.fromkeys(value for values, _ in found for value in values))
            classes = [cls for cls in given if cls is not None]
            may_be_else = None in given or any(unsure for _, unsure in found)
            if None in given:
                self._undecided()
            if not classes:
                known, may_be_else = [None], False
            elif may_be_else:
                known = [*classes, None]
            else:
                above = self._above_all(classes)
                known = [above] if above is not None else classes
            return known, may_be_else, frozenset(self.reads), frozenset(self.beside)
        finally:
            self.reads, self.beside = outer, outer_beside

    def _undecided(self) -> None:
        self.beside.add(_NOBODY_KNOWS)

    def _above_all(self, classes: Collection[str]) -> str | None:
        """The one of ``classes`` that all others are below."""
        return next((cls for cls in classes if all(other == cls or cls in self._certain_bases(other) for other in classes)), None)

    class_ref = resolver_names.class_ref
    type_classes = resolver_names.type_classes
    _read_from = resolver_names._read_from
    _read_with = resolver_names._read_with
    _type_classes = resolver_names._type_classes
    _bounds = resolver_names._bounds
    _outside_type = resolver_names._outside_type
    _type_alias = resolver_names._type_alias
    alias_uses = resolver_names.alias_uses
    is_type = resolver_names.is_type
    typing_name = resolver_names._method_typing_name
    imported_as = resolver_names._method_imported_as
    type_behind = resolver_names.type_behind
    _types_of_variables = resolver_names._types_of_variables
    _uses_of_alias = resolver_names._uses_of_alias
    _values_of_aliases = resolver_names._values_of_aliases
    _source = resolver_names._source
    _file_aliases = resolver_names._file_aliases
    module_hints = resolver_names.module_hints
    imported_value = resolver_names.imported_value
    _origins = resolver_names._origins
    called_module_value = resolver_values.called_module_value
    called_value = resolver_values.called_value
    _called_there = resolver_values._called_there
    _called_by_type = resolver_values._called_by_type
    _is_a_class = resolver_values._is_a_class
    _def_itself = resolver_values._def_itself
    _one_called = resolver_values._one_called
    _defs_there = resolver_values._defs_there
    _def_there = resolver_values._def_there
    _imported_registry_call = resolver_values._imported_registry_call
    _registry_literal = resolver_values._registry_literal
    _registry_entry_call = resolver_values._registry_entry_call
    _given_def = resolver_values._given_def
    _gives_a_def = resolver_values._gives_a_def
    _any_called = resolver_values._any_called
    _held_by_name = resolver_values._held_by_name
    _held_by_attribute = resolver_values._held_by_attribute
    _callee_on = resolver_values._callee_on
    _callee_of = resolver_values._callee_of
    _as_callee = resolver_values._as_callee
    _called_part = resolver_values._called_part
    _bound_method = resolver_values._bound_method
    called_attribute = resolver_values.called_attribute
    _name_origin = resolver_values._name_origin
    _value_origin = resolver_values._value_origin
    _imported_from = resolver_values._imported_from
    _naming_it = resolver_values._naming_it
    _origin_when_asked = resolver_values._origin_when_asked
    _import_target = resolver_values._import_target
    class_object = resolver_values.class_object
    is_class_object = resolver_values.is_class_object
    _named_class = resolver_values._named_class
    _bound_in = resolver_values._bound_in
    _called_by_name = staticmethod(resolver_values._called_by_name)
    _dotted = resolver_values._dotted
    module_of = resolver_values.module_of
    _submodule = resolver_values._submodule
    _loaders = resolver_values._loaders
    from_hint = resolver_types.from_hint
    exact = resolver_types.exact
    exact_attr = resolver_types.exact_attr
    _returns_exactly = resolver_types._returns_exactly
    _returned_exactly = resolver_types._returned_exactly
    _all_exact = resolver_types._all_exact
    _fixture_rule = resolver_types._fixture_rule
    fixtures_of = resolver_types.fixtures_of
    fixture = resolver_types.fixture
    _fixture = resolver_types._fixture
    _how_to_look = resolver_types._how_to_look
    _class_around = resolver_types._class_around
    fixtures = resolver_types.fixtures
    _result_rule = resolver_types._result_rule
    _annotation_rule = resolver_types._annotation_rule
    _checked_class_rule = resolver_types._checked_class_rule
    _checked_class = resolver_types._checked_class
    _classref_rule = resolver_types._classref_rule
    _local_class_rule = resolver_types._local_class_rule
    _call_rule = resolver_types._call_rule
    _gives_at_once = resolver_types._gives_at_once
    _declared_call = resolver_types._declared_call
    _chain_rule = resolver_types._chain_rule
    _step = resolver_types._step
    forget_steps = resolver_types.forget_steps
    _one_of_rule = resolver_types._one_of_rule
    _handed_on = resolver_types._handed_on
    _handed_rule = resolver_types._handed_rule
    _gathered = resolver_types._gathered
    _given_rule = resolver_types._given_rule
    _given_class = resolver_types._given_class
    _given_text = resolver_types._given_text
    _stepped_rule = resolver_types._stepped_rule
    _stepped_class = resolver_types._stepped_class
    _checked_flow_rule = resolver_types._checked_flow_rule
    _checked_flow_class = resolver_types._checked_flow_class
    _of_class_rule = resolver_types._of_class_rule
    _below = resolver_types._below
    _builtin_type = resolver_types._builtin_type
    _values = resolver_types._values
    _when_falsy = resolver_types._when_falsy
    _can_be_falsy = resolver_types._can_be_falsy
    _names_its_truth = resolver_types._names_its_truth
    _applied_rule = resolver_types._applied_rule
    _made_text = resolver_types._made_text
    _callable_parts = resolver_types._callable_parts
    _type_argument = resolver_types._type_argument
    _handed_over = resolver_types._handed_over
    _parameters = resolver_types._parameters
    _decorated_rule = resolver_types._decorated_rule
    _gives_back = resolver_types._gives_back
    _is_type_variable = resolver_types._is_type_variable
    _type_variables = resolver_types._type_variables
    _elem_rule = resolver_types._elem_rule
    _out_of = resolver_types._out_of
    _held_there = resolver_types._held_there
    _element_text = resolver_types._element_text
    _item_rule = resolver_types._item_rule
    _call_item_rule = resolver_types._call_item_rule
    ruled_out_classes = resolver_types.ruled_out_classes
    _not_instance_rule = resolver_types._not_instance_rule
    _hint_classes = resolver_types._hint_classes
    _is_subclass = resolver_types._is_subclass
    _chain_class = resolver_types._chain_class
    _item_class = resolver_types._item_class
    _item_text = resolver_types._item_text
    _declared_item = resolver_types._declared_item
    module_member = resolver_values.module_member
    _given_when_asked = resolver_values._given_when_asked
    _asked_for = resolver_values._method__asked_for
    at_path = resolver_values.at_path
    star_member = resolver_values.star_member
    constant = resolver_values.constant
    named = resolver_values.named
    is_bound_again = resolver_values.is_bound_again
    behind = resolver_values.behind
    _behind = resolver_values._behind
    module_bound = resolver_values.module_bound
    _aliases_of = resolver_values._aliases_of
    _star_source = resolver_values._star_source
    ways_to = resolver_values.ways_to
    _find_ways_to = resolver_values._find_ways_to
    _find_star_source = resolver_values._find_star_source
    _own_name = resolver_values._own_name
    _from_stars = resolver_values._from_stars
    _giving = resolver_values._giving
    is_replaced = resolver_values.is_replaced
    _replacing = resolver_values._replacing
    _scope = resolver_values._scope
    _method = resolver_values._method
    _name_hint = staticmethod(resolver_returns._name_hint)
    _declared_text = resolver_returns._declared_text
    _chain_declared_text = resolver_returns._chain_declared_text
    _awaited_def = resolver_returns._awaited_def
    _called_def = resolver_returns._called_def
    _awaitable_text = resolver_returns._awaitable_text
    _entered_class = resolver_returns._entered_class
    _entered_text = resolver_returns._entered_text
    _makes_a_manager = resolver_returns._makes_a_manager
    _yielded = resolver_returns._yielded
    outside_name = resolver_returns.outside_name
    _subscripted_text = resolver_returns._subscripted_text
    _container_call_text = resolver_returns._container_call_text
    _text_class = resolver_returns._text_class
    _chain_owner = resolver_returns._chain_owner
    _callee = resolver_returns._callee
    _return_type = resolver_returns._return_type
    _return_type_read = resolver_returns._return_type_read
    _without_what_others_say = resolver_returns._without_what_others_say
    _as_field = resolver_returns._as_field
    _class_head = resolver_returns._class_head
    _doubt_what_wraps = resolver_returns._doubt_what_wraps
    _is_handed_on = resolver_returns._is_handed_on
    _decorator_hands_on = resolver_returns._decorator_hands_on
    _decorated_binding = resolver_returns._decorated_binding
    _decorator_binding = resolver_returns._decorator_binding
    _read_decorators = resolver_returns._read_decorators
    _late_module_decorator = resolver_returns._late_module_decorator
    _decorator_effect = resolver_returns._decorator_effect
    _held_in_a_module = resolver_returns._held_in_a_module
    _method_of_what_is_held = resolver_returns._method_of_what_is_held
    _each_def_of = resolver_returns._each_def_of
    _runs_it_as_it_is = resolver_returns._runs_it_as_it_is
    _return_text = resolver_returns._return_text
    _returns = resolver_returns._returns
    _is_overloaded = resolver_returns._is_overloaded
    _is_an_overload = resolver_returns._is_an_overload
    _gives_itself = resolver_returns._gives_itself
    _body_gives = resolver_returns._body_gives
    _gives_its_own_type = resolver_returns._gives_its_own_type
    _returned = resolver_returns._returned
    _one_returned = resolver_returns._one_returned
    _may_give_its_own = resolver_returns._may_give_its_own
    _returned_hints = resolver_returns._returned_hints
    _inside = resolver_returns._inside
    _seen_from = resolver_returns._seen_from
    _class_over = resolver_returns._class_over
    lineage = resolver_names.lineage
    statement = resolver_names.statement
    tree = resolver_names.tree
    _defs = resolver_names._defs
    _bases = resolver_names._bases
    _declared_bases = resolver_names._declared_bases
    possible_bases = resolver_names.possible_bases
    _nearest = resolver_names._nearest
    _search_order = resolver_names._search_order
    _ordered = resolver_names._ordered
    _certain_bases = resolver_names._certain_bases
    _base = resolver_names._base
    in_scope = resolver_names.in_scope
    import_binds = resolver_names.import_binds
    lookup_bases = resolver_names.lookup_bases
    attr_hint = resolver_names.attr_hint
    _reads_module = resolver_names._reads_module
    _assigned = resolver_names._assigned
    own_or_inherited = resolver_names.own_or_inherited
    held_classes = resolver_names.held_classes
    _lineage = resolver_names._lineage
    _binds = resolver_names._binds
    _always_bound = resolver_names._always_bound
    _class_seen = resolver_names._class_seen
    _line_set = resolver_names._line_set
    attr_type = resolver_names.attr_type
    _attr_class = resolver_names._attr_class
    _beside_a_type = resolver_names._beside_a_type
    lookup = resolver_names.lookup
    runs_to_make = resolver_names.runs_to_make
    _has_init_of_dataclass = resolver_names._has_init_of_dataclass
    dataclass_options = resolver_names.dataclass_options
    _takes_calls_itself = resolver_names._takes_calls_itself
    _lookup = resolver_names._lookup
    _there = resolver_names._there

    _HINT_RULES: ClassVar[dict[str, Callable[..., str | None]]] = {
        "annotation": _annotation_rule,
        "checked_class": _checked_class_rule,
        "fixture": _fixture_rule,
        "result": _result_rule,
        "classref": _classref_rule,
        "local_class": _local_class_rule,
        "constructor": _call_rule,
        "call_attr": _call_rule,
        **dict.fromkeys(_CHAIN_HOWS, _chain_rule),
        "not_instance": _not_instance_rule,
        "one_of": _one_of_rule,
        "given": _given_rule,
        "stepped": _stepped_rule,
        "checked_flow": _checked_flow_rule,
        "of_class": _of_class_rule,
        "handed": _handed_rule,
        "elem": _elem_rule,
        "item": _item_rule,
        "applied": _applied_rule,
        "decorated": _decorated_rule,
        "call_item": _call_item_rule,
    }
