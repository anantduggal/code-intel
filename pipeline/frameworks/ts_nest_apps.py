"""The apps of a NestJS project, and what each puts before the path of a controller.

An app is what ``NestFactory.create(AppModule)`` is given (in a test, ``createNestApplication()`` of a testing module). Its controllers are those
of its module and of all that this one ``imports``, over any between, in whatever package they stand, as Nest's own ``DependenciesScanner`` finds
them (packages/core/scanner.ts); so one that two apps reach has a route in each. ``createMicroservice`` and ``createApplicationContext`` serve no
HTTP. ``setGlobalPrefix`` and ``enableVersioning`` are of the app that stands before them: it is followed through constants, variables, the
parameters of a function to its callers, and what a function gives back; where it cannot be, the front of the paths of each app whose file loads
theirs is open, if nothing else is said of it.

One that no code is seen to start, ``app.listen(80)`` or ``app.init()``, nor to tell any of this, counts only where no other app has the
controller: it is made to read the settings, or to write the documentation of the routes.

A controller that no app is seen to reach has the address that all apps would give it; where they differ, the front of its path is open.
"""

from __future__ import annotations

import functools
import re
import weakref
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.route_match import ANY
from pipeline.frameworks.tsindex import TsIndex
from pipeline.ts_flow import Flow, Marks
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_recover import called, calling
from pipeline.ts_scopes import CLASSES, FUNCTIONS, binder, in_one_case_only, parameters
from pipeline.ts_texts import NAMES, may_have, member, text_of

_NEUTRAL = ""  # the version of a route that has none in its address: ``VERSION_NEUTRAL``
_MOST_FORMS = 16  # of one ``exclude`` with optional parts
_MOST_STEPS = 8  # constants followed from one to the next
_WILD = re.compile(r"(\(\.\*\)|[:*][A-Za-z_$][\w$]*|[*+](?=/|$))")

Place = tuple[str, Any]  # (file, expression)
ClassAt = tuple[str, str]  # (file, name)
_ROOT = ("", "")  # the module without a name that a test makes its app of
CallAt = tuple[str, int]  # (file, where it ends): ``made().then(..)`` starts where ``made()`` does
Versions = list[str] | None  # with ANY for one that is computed when the code runs; None where none is said
Decorated = tuple[str, Any, list[tuple[str, list[Any]]]]  # (file, class node, [(decorator name, arguments)])

# The names _calls looks for across the whole project. A helper need not import Nest.
FACTORIES = ("NestFactory", "createNestApplication")
START = ("listen", "init")
SETTINGS = ("setGlobalPrefix", "enableVersioning")
ROUTER = ("RouterModule",)
_WORDS = tuple(word.encode() for word in (*FACTORIES, *START, *SETTINGS, *ROUTER))
# Marks.words needs a whole name, including when an import gives it a local alias.
# An ASCII identifier character beside it rules that out (for example, initialize is not init).
APP_WORD = re.compile(rb"(?<![\w$])(?:" + b"|".join(_WORDS) + rb")(?![\w$])")


@dataclass(frozen=True)
class Prefix:
    """What ``app.setGlobalPrefix("api", { exclude })`` says of the addresses: https://docs.nestjs.com/faq/global-prefix."""

    text: str = ""
    excluded: tuple[tuple[str | None, re.Pattern[str]], ...] = ()  # (method or None for any, path)

    def before(self, verb: str, path: str) -> str:
        """What stands before a path, which Nest compares as it is written, without the version."""
        return "" if any(method in (None, verb) and pattern.fullmatch(path) for method, pattern in self.excluded) else self.text


@dataclass(frozen=True)
class Versioning:
    """What ``app.enableVersioning()`` says of them: https://docs.nestjs.com/techniques/versioning."""

    in_path: bool | None = True  # None where that cannot be read
    prefix: str = "v"
    default: tuple[str, ...] = ()

    def parts(self, said: Versions) -> list[str]:
        """What stands in the address for the versions that a route has."""
        versions = said or [*self.default]
        if self.in_path is False or not versions:
            return [""]
        return [version if version in (_NEUTRAL, ANY) else self.prefix + version if self.in_path else ANY for version in versions]


_ANY_VERSION = Versioning(None, default=(ANY,))  # nobody can say how, nor whether there is one by default


class Front(NamedTuple):
    """What an app puts before the path of a controller."""

    prefix: Prefix = Prefix()
    versioning: Versioning = Versioning(in_path=False)
    module: str = ""  # the path of the module that lists the controller


class _Origin(NamedTuple):
    at: Place | None  # None for what cannot be read
    calls: frozenset[CallAt]  # the calls of functions of the project gone through


@dataclass(eq=False)
class _App:
    files: frozenset[str]  # where it is made, and where a function that makes it is given its module: ``bootstrap(AppModule)``
    in_a_test: bool
    root: _Origin
    prefixes: set[Prefix] = field(default_factory=set)
    versionings: set[Versioning] = field(default_factory=set)
    unsure: set[str] = field(default_factory=set)  # what code may tell it of which nobody can say what app it means: "setGlobalPrefix"
    is_started: bool = False
    paths: dict[ClassAt, str] = field(default_factory=dict)  # that ``RouterModule.register`` gives its modules
    is_open: bool = False  # a part of such a tree cannot be read
    listed: dict[ClassAt, dict[ClassAt, None]] = field(default_factory=lambda: defaultdict(dict))  # controller -> the modules that list it

    @property
    def prefix(self) -> Prefix:
        none = Prefix(ANY if "setGlobalPrefix" in self.unsure else "")
        return next(iter(self.prefixes), none) if len(self.prefixes) < 2 else Prefix(ANY)

    @property
    def versioning(self) -> Versioning:
        none = _ANY_VERSION if "enableVersioning" in self.unsure else Versioning(in_path=False)
        return next(iter(self.versionings), none) if len(self.versionings) < 2 else _ANY_VERSION

    @property
    def is_meant(self) -> bool:
        """Whether it is made to serve."""
        return self.is_started or bool(self.prefixes or self.versionings or self.unsure)

    def front(self, module: ClassAt | None) -> Front:
        """What stands before the controllers of a module; None for one that nobody can name."""
        no_path = ANY if self.is_open or (module is None and any(self.paths.values())) else ""
        return Front(self.prefix, self.versioning, self.paths.get(module, no_path) if module is not None else no_path)


class NestApps:
    def __init__(self, idx: TsIndex, classes: list[Decorated], app_words: Mapping[str, list[str]]) -> None:
        self.ctx, self.idx = idx.ctx, idx
        self.app_words = app_words
        self.factories: set[str] = set()
        self.origins = _Origins(idx)
        self.classes: dict[ClassAt, Decorated] = {(one[0], tsast.txt(one[1].child_by_field_name("name"))): one for one in classes}
        self.made: dict[CallAt, list[_App]] = defaultdict(list)
        self.nobodys: set[bool] = set()  # whether a test says it: a part of the address, of an app that is not found
        for file, call in self._calls(*FACTORIES):
            for root in self._roots(file, call):
                made_in = frozenset({file, *(at for at, _ in root.calls)})
                self.made[file, call.node.end_byte].append(_App(made_in, any(map(self.ctx.loaded_by_tests, made_in)), root))
        self.apps = [app for apps in self.made.values() for app in apps]
        self._say()
        trees = {(file, call.node.end_byte): (file, call) for file, call in self._calls(*ROUTER) if self._is_tree(file, call)}
        for app in self.apps:
            for at in self._reach(app):
                trees.pop(at, None)
        for file, call in trees.values():  # no app is seen to import it: which one has these paths nobody can say
            for app in self.apps:
                if app.in_a_test == bool(self.ctx.loaded_by_tests(file)):
                    self._plant(app, file, call, is_sure=False)

    def fronts(self, controller: ClassAt) -> list[Front]:
        """One for each app that serves a controller, and for each path there. A test's app says nothing of the application's controllers."""
        in_a_test = bool(self.ctx.loaded_by_tests(controller[0]))
        near = [app for app in self.apps if app.in_a_test == in_a_test]
        having = [app for app in near if controller in app.listed]
        if serving := [app for app in having if app.is_meant] or having:
            return [*dict.fromkeys(app.front(module) for app in serving for module in app.listed[controller])]
        # It is brought in where nobody can see it, or not at all: where all apps put the same before it, that is its address, or it has none.
        listing: list[ClassAt | None] = [*self._listing.get(controller, ())] or [None]
        possible = {app.front(module) for app in [app for app in near if app.is_meant] or near for module in listing}
        if in_a_test in self.nobodys or len(possible) > 1:
            return [Front(Prefix(ANY))]
        return [*possible] or [Front()]

    @functools.cached_property
    def _listing(self) -> dict[ClassAt, list[ClassAt]]:
        """A controller -> the modules that list it, whether an app imports them or not."""
        out = defaultdict[ClassAt, list[ClassAt]](list)
        for module, (file, _, decorators) in self.classes.items():
            options = next((args[0] for name, args in decorators if name == "Module" and args), None)
            read = self.idx.value(file, options) if options is not None else None
            for one in self._listed(*read, "controllers", frozenset()) if read is not None else ():
                if one is not None and (at := class_at(self.idx, *one)) is not None:
                    out[at].append(module)
        return dict(out)

    def _calls(self, *words: str, files: Iterable[str] | None = None) -> Iterator[tuple[str, tsast.Call]]:
        """Each call ``x.word(..)`` or ``word.x(..)``."""
        # any file: ``export const setup = (app) => app.setGlobalPrefix("api")`` needs nothing of Nest
        wanted = set(words)
        for file in self.app_words if files is None else files:
            if wanted.isdisjoint(self.app_words.get(file, ())):
                continue
            for word in self.origins.places(file, wanted):
                around = word.parent
                call = tsast.as_call(calling(around)) if around is not None and around.type == "member_expression" else None
                if call is not None:
                    yield file, call

    # -- the apps, and what is said of each ----------------------------------------------------------------------------

    def _roots(self, file: str, call: tsast.Call) -> Iterator[_Origin]:
        """What an app is made of. Each call of the function that makes it, ``bootstrap(AppModule)``, makes one of its own."""
        is_made = call.method == "create" and bool(call.args) and is_nests(self.idx, (file, call.receiver), "NestFactory")
        if not is_made and call.method != "createNestApplication":
            return
        for calls in self.origins.ways_to(file, call.node):
            yield from self.origins.of(file, call.args[0], calls) if is_made else self._tested(file, call.receiver, calls)

    def _tested(self, file: str, node: Any, calls: frozenset[CallAt], inside: frozenset[int] = frozenset()) -> Iterator[_Origin]:
        """What ``Test.createTestingModule({ ... })`` is given, behind ``.overrideProvider(...)`` and ``.compile()``."""
        if node is None or node.id in inside:
            return
        for origin in self.origins.of(file, node, calls):
            call = tsast.as_call(origin.at[1]) if origin.at is not None else None
            if origin.at is None or call is None:
                yield _Origin(None, origin.calls)
            elif call.method == "createTestingModule" and call.args:
                yield from self.origins.of(origin.at[0], call.args[0], origin.calls)
            else:
                yield from self._tested(origin.at[0], call.receiver, origin.calls, inside | {node.id})

    def _say(self) -> None:
        """Gives each app its prefix and its versions, and says which are started."""
        for file, call in self._calls(*START) if len(self.apps) > 1 else ():
            apps = self._said_of(file, call) if call.method in ("listen", "init") else []
            for app in apps if apps is not None else self.apps:
                app.is_started |= apps is not None or file in app.files  # ``apps.map((app) => app.init())``, where they are made
        for file, call in self._calls(*SETTINGS):
            if call.method not in ("setGlobalPrefix", "enableVersioning") or (call.method == "setGlobalPrefix" and not call.args):
                continue
            apps = self._said_of(file, call)
            if apps is None:
                near = self.ctx.that_load(file)
                if not (loading := [app for app in self.apps if not app.files.isdisjoint(near)]):
                    self.nobodys.add(bool(self.ctx.loaded_by_tests(file)))
                for app in loading:
                    app.unsure.add(call.method)
            started = self._started_above(file, call.node) if apps else set[_App]()
            for app in apps or ():
                may_be_without = app in started or in_one_case_only(call.node)
                if call.method == "setGlobalPrefix":
                    app.prefixes |= {self._prefix(file, call.args), *([Prefix()] if may_be_without else [])}
                else:
                    app.versionings |= {self._versioning(file, call.args[:1]), *([Versioning(False)] if may_be_without else [])}

    def _started_above(self, file: str, node: Any) -> set[_App]:
        """The apps that the same function starts before it comes to this, ``if (x) { await app.listen(1); return }``: Nest puts the addresses
        together as an app starts. ``app.get(Cache).init()`` does not start it."""
        found = set[_App]()
        for _, call in self._calls(*START, files=[file]):
            if call.method in ("listen", "init") and call.node.end_byte < node.start_byte and _function_of(call.node) == _function_of(node):
                for origin in self.origins.of(file, call.receiver):
                    made = tsast.as_call(origin.at[1]) if origin.at is not None else None
                    if origin.at is not None and made is not None:
                        found |= {*self.made.get((origin.at[0], made.node.end_byte), ())}
        return found

    def _said_of(self, file: str, call: tsast.Call) -> list[_App] | None:
        """The apps that a call is made on; None where nobody can say."""
        found, is_known = dict[_App, None](), True
        for site, calls in self._sites(file, call.receiver):
            apps = self.made[site] if site is not None else []
            found |= dict.fromkeys([app for app in apps if app.root.calls & calls] or apps)
            is_known &= site is not None
        return [*found] if found or is_known else None

    def _sites(
        self, file: str, node: Any, calls: frozenset[CallAt] = frozenset(), inside: frozenset[int] = frozenset()
    ) -> Iterator[tuple[CallAt | None, frozenset[CallAt]]]:
        """(where it is made, the calls gone through) of the app that an expression stands for, also behind ``app.enableCors()``, which gives it
        back; None where nobody can say, and nothing for what is no app that serves HTTP."""
        if node is None or node.id in inside:
            return
        for origin in self.origins.of(file, node, calls):
            made = tsast.as_call(origin.at[1]) if origin.at is not None else None
            if origin.at is None:
                yield None, origin.calls
            elif made is None:
                if tsast.txt(origin.at[1]) not in self.idx.module(origin.at[0]).bindings:  # else a package's: ``Sentry.init()``
                    yield None, origin.calls
            elif (site := (origin.at[0], made.node.end_byte)) in self.made:
                yield site, origin.calls
            elif made.receiver is None:
                yield None, origin.calls
            elif not is_nests(self.idx, (origin.at[0], made.receiver), "NestFactory"):  # else ``createMicroservice``
                yield from self._sites(origin.at[0], made.receiver, origin.calls, inside | {node.id})

    def _prefix(self, file: str, args: list[Any]) -> Prefix:
        text, options = self.idx.text(file, args[0]), self.idx.value(file, args[1]) if len(args) > 1 else None
        if len(args) < 2:
            return Prefix(text)
        if options is None or options[1].type != "object":
            return Prefix(ANY)
        excluded, exclude = list[tuple[str | None, re.Pattern[str]]](), member(options[1], "exclude")
        if exclude is None and may_have(options[1], "exclude"):
            text = ANY
        for entry in self._excluded(options[0], exclude) if exclude is not None else ():
            if entry is None:  # any path may be without the prefix
                text = ANY
            else:
                excluded.append(entry)
        return Prefix(text, tuple(excluded))

    def _excluded(self, file: str, node: Any, inside: frozenset[int] = frozenset()) -> Iterator[tuple[str | None, re.Pattern[str]] | None]:
        """Each entry of a list, also those of ``...LANGUAGES.map((language) => `/${language}{/*rest}`)``. None for what cannot be read."""
        for origin in self.origins.of(file, node):
            at, value = origin.at or (file, None)
            call, array = tsast.as_call(value), value if value is not None and value.type == "array" and value.id not in inside else None
            if call is not None and call.method == "map" and call.args and call.args[0].type in FUNCTIONS:
                names = [name for nth, name, key, _ in _taken_by(call.args[0]) if nth == 0 and not key]
                for one in self._elements(at, call.receiver):
                    known = one is not None and bool(names)
                    yield from (self._entry(at, back, {names[0]: one}) if known else None for back in _given_back(call.args[0]))
            elif array is None or self.idx.changes.is_written(at, array):
                yield None
            for one in array.named_children if array is not None else ():
                if one.type == "spread_element":
                    yield from self._excluded(at, one.named_children[0], inside | {array.id if array is not None else 0})
                elif one.type != "comment":
                    yield from (self._entry(*found.at, {}) if found.at is not None else None for found in self.origins.of(at, one))

    def _entry(self, file: str, node: Any, given: Mapping[str, Place | None]) -> tuple[str | None, re.Pattern[str]] | None:
        """``"health"`` or ``{ path: "health", method: RequestMethod.GET }``, with what the names of a function are given; None for what cannot be
        read."""
        method, path, node = None, None, unwrap_expression(node)
        if node.type == "object":
            method, path = member(node, "method"), member(node, "path")
            if path is None or (method is None and may_have(node, "method")):
                return None
        verb = member_of(self.idx, last(self.idx, file, method), "RequestMethod") if method is not None else "ALL"
        pattern = _pattern(self._worked_out(file, path if path is not None else node, given))
        return (None if verb == "ALL" else verb, pattern) if verb is not None and pattern is not None else None

    def _worked_out(self, file: str, node: Any, given: Mapping[str, Place | None]) -> str:
        """The text of an expression, also of ``ROUTE.substring(1)`` where the text is known."""

        def declared(at: str, name: Any) -> Place | None:
            return given.get(tsast.txt(name)) or self.idx.declared(at, name)

        def beyond(at: str, node: Any, steps: int) -> str:
            call = tsast.as_call(node)
            places = [tsast.txt(one) for one in call.args] if call is not None and call.method in ("slice", "substring") else []
            text = text_of(at, call.receiver, declared, recur, steps + 1) if call is not None and places else ANY
            if ANY in text or len(places) > 2 or not all(place.isdecimal() for place in places):
                return ANY
            start, end = [*map(int, places), len(text)][:2]
            if call is not None and call.method == "substring":  # it turns them round where the end is the smaller one
                start, end = sorted((start, end))
            return text[start:end]

        # A direct reference to itself would keep declared, this resolver and all its trees until cyclic collection.
        recur = weakref.proxy(beyond)
        return self.idx.text(file, node, declared, beyond)

    def _versioning(self, file: str, args: list[Any]) -> Versioning:
        held = self.idx.value(file, args[0]) if args else None
        if held is None or held[1].type != "object":
            return _ANY_VERSION if args else Versioning()
        at, options = held
        kind, prefix = last(self.idx, at, tsast.object_value(options, "type")), tsast.object_value(options, "prefix")
        in_path = member_of(self.idx, kind, "VersioningType") or (None if kind[1] is not None or may_have(options, "type") else "none")
        text = "v" if prefix is None else "" if tsast.txt(prefix) == "false" else self.idx.text(at, prefix)
        default = versions(self.idx, at, tsast.object_value(options, "defaultVersion")) or ()
        return Versioning(in_path == "URI" if in_path is not None else None, text, tuple(default))

    # -- the modules that an app reaches -------------------------------------------------------------------------------

    def _reach(self, app: _App) -> set[CallAt]:
        """Fills in the controllers of an app and the paths of its modules; gives the ``RouterModule.register`` calls that it imports."""
        trees, seen = dict[CallAt, tuple[str, tsast.Call]](), set[tuple[str, int]]()
        todo: list[tuple[Place | None, ClassAt | None]] = [(app.root.at, None)]  # with the module that a list without a name is of
        while todo:
            held, of = todo.pop()
            if held is None or (held[0], held[1].id) in seen:
                continue
            seen.add((held[0], held[1].id))
            file, node = held
            call, module = tsast.as_call(node), class_at(self.idx, file, node)
            if node.type == "object":
                named = tsast.object_value(node, "module")
                of = (class_at(self.idx, file, named) if named is not None else None) or of
                todo += [((file, named), of)] if named is not None else []
                for controller in self._listed(file, node, "controllers", app.root.calls):
                    at = class_at(self.idx, *controller) if controller is not None else None
                    if at is not None:
                        app.listed[at][of or _ROOT] = None
                todo += [(one, None) for one in self._listed(file, node, "imports", app.root.calls)]
            elif call is not None and self._is_tree(file, call):
                trees[file, call.node.end_byte] = (file, call)
            elif call is not None:
                todo += self._brought_in(file, call, app.root.calls)
            elif module in self.classes:
                at, cls, decorators = self.classes[module]
                options = next((args[0] for name, args in decorators if name == "Module" and args), None)
                read = self.idx.value(at, options) if options is not None and (at, cls.id) not in seen else None
                seen.add((at, cls.id))
                todo += [(read, module)] if read is not None and read[1].type == "object" else []
        for file, call in trees.values():
            self._plant(app, file, call)
        return {*trees}

    def _brought_in(self, file: str, call: tsast.Call, calls: frozenset[CallAt]) -> Iterator[tuple[Place | None, ClassAt | None]]:
        """The modules of ``forwardRef(() => Users)``, of ``Users.forRoot()``, and those that such a call is given:
        ``ConditionalModule.registerWhen(Users, "USERS")``, ``JwtModule.registerAsync({ imports: [Config] })``."""
        module = class_at(self.idx, file, call.receiver)
        if module in self.classes:
            yield (file, unwrap_expression(call.receiver)), None
            self.factories.add(module[0])
            body = self.classes[module][1].child_by_field_name("body")
            for method in body.named_children if body is not None else ():
                if method.type == "method_definition" and tsast.txt(method.child_by_field_name("name")) == call.method:
                    yield from ((one.at, module) for given in _given_back(method) for one in self.origins.of(module[0], given, calls))
        for argument in call.args:
            if argument.type in FUNCTIONS:
                if is_nests(self.idx, (file, call.callee), "forwardRef"):
                    yield from ((one.at, None) for given in _given_back(argument) for one in self.origins.of(file, given, calls))
            elif argument.type == "object":
                yield from ((one, None) for one in self._listed(file, argument, "imports", calls))
            elif class_at(self.idx, file, argument) in self.classes:
                yield (file, argument), None

    def _listed(self, file: str, options: Any, key: str, calls: frozenset[CallAt]) -> Iterator[Place | None]:
        listed = tsast.object_value(options, key)
        return self._elements(file, listed, calls) if listed is not None else iter(())

    def _elements(
        self, file: str, node: Any, calls: frozenset[CallAt] = frozenset(), inside: frozenset[int] = frozenset()
    ) -> Iterator[Place | None]:
        """Each one of a list, in all ways in which it may be made: also those that it spreads, ``...(inShop ? [Orders] : [])``, and those of
        ``[Users, inShop && Orders].filter(Boolean)``. None for what cannot be read."""
        inside |= {node.id}
        for origin in self.origins.of(file, node, calls):
            call = tsast.as_call(origin.at[1]) if origin.at is not None else None
            if (
                origin.at is None
                or origin.at[1].id in inside - {node.id}
                or (origin.at[1].type != "array" and (call is None or call.receiver is None))
            ):
                yield None
            elif call is not None:
                yield from self._elements(origin.at[0], call.receiver, calls, inside | {origin.at[1].id})
                yield None
            else:
                at, array = origin.at
                if self.idx.changes.is_written(at, array):  # modules.push(Orders)
                    yield None
                for one in array.named_children:
                    if one.type == "spread_element":
                        yield from self._elements(at, one.named_children[0], calls, inside | {array.id})
                    elif one.type != "comment":
                        yield from (found.at for found in self.origins.of(at, one, calls))

    # -- the paths of the modules --------------------------------------------------------------------------------------

    def _is_tree(self, file: str, call: tsast.Call) -> bool:
        return call.method == "register" and bool(call.args) and is_nests(self.idx, (file, call.receiver), "RouterModule")

    def _plant(self, app: _App, file: str, call: tsast.Call, is_sure: bool = True) -> None:
        """Gives the modules of an app the paths of ``RouterModule.register([...])``."""
        own = dict[ClassAt, str]()
        for module, path in self._tree(file, call.args[0], None, app.root.calls):
            if module is None:
                app.is_open = True
            else:
                own[module] = path if is_sure else ANY  # of one that stands there twice the last path counts
        for module, path in own.items():  # which of two trees comes last nobody can say
            app.paths[module] = path if app.paths.get(module, path) == path else ANY

    def _tree(
        self, file: str, node: Any, parent: str | None, calls: frozenset[CallAt], inside: frozenset[int] = frozenset()
    ) -> Iterator[tuple[ClassAt | None, str]]:
        """(module, path) in the order of Nest's ``flattenRoutePaths``: the children that are a class have the path of their parent, then each
        module, and at once what is below it. (None, "") for what cannot be read."""
        each = [*self._elements(file, node, calls)]
        for held in each:
            module = class_at(self.idx, *held) if held is not None and held[1].type != "object" else None
            if held is None or (held[1].type != "object" and (parent is not None or module is None)):
                yield module, parent or ""
        for at, item in (held for held in each if held is not None and held[1].type == "object"):
            path, module, children = (tsast.object_value(item, key) for key in ("path", "module", "children"))
            full = routes.join(parent or "", self.idx.text(at, path)) if path is not None else parent or ""
            if module is not None and path is not None:
                yield class_at(self.idx, at, module), full
            if children is not None and item.id not in inside:
                yield from self._tree(at, children, full, calls, inside | {item.id})


class _Origins:
    """What an expression may stand for, behind variables, parameters and functions of the project."""

    def __init__(self, idx: TsIndex) -> None:
        self.ctx, self.idx = idx.ctx, idx
        self._marks: dict[str, Marks] = {}
        self._flows: dict[tuple[str, int, str], Flow] = {}
        self._callers: dict[tuple[str, int], list[tuple[str, tsast.Call, frozenset[CallAt]]]] = {}
        self._asked: set[tuple[str, int, str]] = set()  # the members that are being looked for: ``a = a.b``

    def of(self, file: str, node: Any, calls: frozenset[CallAt] = frozenset()) -> list[_Origin]:
        found, todo, seen = list[_Origin](), [_Origin((file, node), calls)], set[tuple[str, int]]()
        while todo:
            origin = todo.pop(0)
            place = (origin.at[0], _awaited(origin.at[1])) if origin.at is not None else None
            if place is None or place[1] is None:
                found.append(_Origin(None, origin.calls))
            elif (place[0], place[1].id) not in seen:
                seen.add((place[0], place[1].id))
                more = self._behind(*place, origin.calls)
                if more is None:
                    found.append(_Origin(place, origin.calls))
                else:
                    todo += more
        return found

    def _behind(self, file: str, node: Any, calls: frozenset[CallAt]) -> list[_Origin] | None:
        """What an expression gets its value from; None for one that is the value."""
        if node.type == "ternary_expression":
            return [_Origin((file, node.child_by_field_name(way)), calls) for way in ("consequence", "alternative")]
        if node.type == "binary_expression" and (sign := tsast.txt(node.child_by_field_name("operator"))) in ("&&", "||", "??"):
            return [_Origin((file, node.child_by_field_name(side)), calls) for side in (("right",) if sign == "&&" else ("left", "right"))]
        if node.type in NAMES:
            return self._of_name(file, node, calls)
        if node.type == "member_expression":
            held, holder = self.idx.declared(file, node), unwrap_expression(node.child_by_field_name("object"))
            if held is not None:
                return [_Origin(held, calls)]
            if holder is not None and holder.type == "this":
                return self._of_this(file, node, calls)
            return self._member(file, holder, tsast.txt(node.child_by_field_name("property")), calls)
        function = self._function(file, called(node)) if node.type == "call_expression" else None
        if function is None:
            return None
        through = calls | {(file, node.end_byte)}
        return [_Origin((function[0], given), through) for given in _given_back(function[1])] or [_Origin(None, through)]

    def _of_name(self, file: str, node: Any, calls: frozenset[CallAt]) -> list[_Origin] | None:
        name, held = tsast.txt(node), self.idx.declared(file, node)
        if held is not None:
            return [_Origin(held, calls)]
        around = binder(node, name, self.idx.binds(file))
        if around is None and name in self.idx.module(file).bindings:
            return None
        flow = self._flow(file, around if around is not None else self.idx.tree(file), name)
        is_given = around is not None and around.type in FUNCTIONS and any(name == taken for _, taken, _, _ in _taken_by(around))
        if not flow.declarations and not is_given:  # a function, a class, or a name of the language
            return None
        out, is_idle = list[_Origin](), False
        for one in sorted(flow.at(node) or (), key=lambda one: one.node.end_byte if one.node is not None else -1):
            if one.how == "set":
                out.append(_Origin((file, one.node), calls))
            elif one.how == "declared" and one.node is not None:
                pattern, value = one.node.child_by_field_name("name"), one.node.child_by_field_name("value")
                key = _key_of(pattern, name)
                out += (
                    [_Origin((file, value), calls)]
                    if key == ""
                    else self._member(file, value, key, calls)
                    if key
                    else [_Origin(None, calls)]
                )
            elif one.how == "own" and is_given:
                given = self._arguments(file, around, name, calls)
                out, is_idle = [*out, *given], is_idle or not given
            elif one.how != "nothing":
                out.append(_Origin(None, calls))
        return out if out or is_idle else [_Origin(None, calls)]

    def _of_this(self, file: str, node: Any, calls: frozenset[CallAt]) -> list[_Origin]:
        """What a class gives its field: ``this.app = await NestFactory.create(AppModule)``."""
        cls, name = node.parent, tsast.txt(node.child_by_field_name("property"))
        while cls is not None and cls.type not in CLASSES:
            cls = cls.parent
        out = list[_Origin]()
        for one in tsast.walk(cls, frozenset({"assignment_expression", "public_field_definition"})) if cls is not None else ():
            into = one.child_by_field_name("left") or one.child_by_field_name("name")
            if tsast.txt(into) == (f"this.{name}" if one.type == "assignment_expression" else name):
                value = one.child_by_field_name("right") or one.child_by_field_name("value")
                out += [_Origin((file, value), calls)] if value is not None else []
        return out or [_Origin(None, calls)]

    def _member(self, file: str, holder: Any, name: str, calls: frozenset[CallAt]) -> list[_Origin]:
        asked = (file, holder.id if holder is not None else 0, name)
        if holder is None or asked in self._asked:
            return [_Origin(None, calls)]
        self._asked.add(asked)
        out = [
            _Origin((one.at[0], value) if one.at is not None and (value := member(one.at[1], name)) is not None else None, one.calls)
            for one in self.of(file, holder, calls)
        ]
        self._asked.discard(asked)
        return out or [_Origin(None, calls)]

    def _arguments(self, file: str, function: Any, name: str, calls: frozenset[CallAt]) -> list[_Origin]:
        """What the callers of a function give its parameter; nothing where nobody runs it."""
        out = list[_Origin]()
        nth, key, default = next((nth, key, default) for nth, taken, key, default in _taken_by(function) if taken == name)
        to = tsast.as_call(function.parent.parent) if function.parent is not None and function.parent.type == "arguments" else None
        if to is not None and to.method == "then" and nth == 0 and to.args[0] == function:  # made().then((app) => ..)
            return self._member(file, to.receiver, key, calls) if key else [_Origin((file, to.receiver), calls)]
        callers = self._calls_of(file, function)  # where the way leads through one of them already, it is that one
        for at, call, before in [one for one in callers if (one[0], one[1].node.end_byte) in calls] or callers:
            through = calls | before | {(at, call.node.end_byte)}
            given = call.args[nth] if nth < len(call.args) else None
            if any(one.type == "spread_element" for one in call.args[: nth + 1]):
                out.append(_Origin(None, through))
            elif given is None:
                out.append(_Origin((file, default) if default is not None and not key else None, through))
            else:
                out += self._member(at, given, key, through) if key else [_Origin((at, given), through)]
        return out if out or self._is_idle(file, function) else [_Origin(None, calls)]

    def ways_to(self, file: str, node: Any) -> list[frozenset[CallAt]]:
        """For each call of the function that an expression stands in, if any: that call."""
        function = _function_of(node)
        callers = self._calls_of(file, function) if function is not None else []
        return [frozenset({(at, call.node.end_byte)}) for at, call, _ in callers] or [frozenset()]

    def _calls_of(self, file: str, function: Any) -> list[tuple[str, tsast.Call, frozenset[CallAt]]]:
        """(file, call, the calls gone through to get there) for each call of a function."""
        if function.parent is not None and function.parent.type == "arguments":
            return [*self._calls_of_a_given(file, function)]
        if (found := self._callers.get((file, function.id))) is None:
            name = _name_of(function)
            names = {name, *(["default"] if self.idx.module(file).default_export == name else [])}
            found = self._callers[file, function.id] = [
                (at, call, frozenset())
                for at in (sorted(self.ctx.that_load(file)) if name and function.type != "method_definition" else ())
                for word in self.places(at, names)
                if (call := tsast.as_call(calling(word))) is not None and self._function(at, word) == (file, function)
            ]
        return found

    def _is_idle(self, file: str, function: Any) -> bool:
        """Whether nothing in the project names a function but its own declaration and the files that import it."""
        name = _name_of(function)
        if not name or function.type == "method_definition" or self.idx.module(file).default_export == name:
            return False
        for at in sorted(self.ctx.that_load(file)):
            for word in self.places(at, {name}):
                around = word.parent
                if around is None:
                    continue
                is_brought = around.type in ("import_specifier", "export_specifier") and around.child_by_field_name("alias") is None
                if not is_brought and not (at == file and around.child_by_field_name("name") == word):
                    return False
        return True

    def _calls_of_a_given(self, file: str, function: Any) -> Iterator[tuple[str, tsast.Call, frozenset[CallAt]]]:
        """Of ``app => app.enableCors()`` in ``bootstrap(AppModule, app => app.enableCors())``: where ``bootstrap`` calls what it is given there."""
        given = tsast.as_call(function.parent.parent)
        to = self._function(file, given.callee) if given is not None else None
        if given is None or to is None:
            return
        name = next((name for nth, name, key, _ in _taken_by(to[1]) if not key and given.args.index(function) == nth), None)
        for node in tsast.walk(to[1], frozenset({"call_expression"})):
            call = tsast.as_call(node)
            callee = unwrap_expression(call.callee) if call is not None else None
            if name and call is not None and callee is not None and callee.type in NAMES and tsast.txt(callee) == name:
                if binder(callee, name, self.idx.binds(to[0])) == to[1]:
                    yield to[0], call, frozenset({(file, given.node.end_byte)})

    def _function(self, file: str, callee: Any) -> Place | None:
        """The function of the project that a name calls."""
        callee = unwrap_expression(callee)
        if callee is None or callee.type not in NAMES:
            return None
        name, held = tsast.txt(callee), self.idx.value(file, callee)
        if held is None or held[1].type not in FUNCTIONS:
            around = binder(callee, name, self.idx.binds(file))
            held = self.idx.function_named(*(self.idx.imported(file, name) or (file, name) if around is None else (file, name)), around)
        return held if held is not None and held[1].type in FUNCTIONS else None

    def _flow(self, file: str, scope: Any, name: str) -> Flow:
        if (flow := self._flows.get((file, scope.id, name))) is None:
            flow = self._flows[file, scope.id, name] = Flow(self.marks_of(file), scope, name, self.idx.binds(file))
        return flow

    def places(self, file: str, names: set[str]) -> Iterator[Any]:
        """Where a file has one of these names, or the one that it imports it by. It is asked for the names and not for its calls: most files have
        none of them."""
        source = self.ctx.source(file) or b""
        if known := {name for name in names if name.encode() in source}:
            marks, bindings = self.marks_of(file), self.idx.module(file).bindings
            for name in sorted(known | {local for local, binding in bindings.items() if binding.imported in names}):
                yield from marks.words(name, marks.root)

    def marks_of(self, file: str) -> Marks:
        if file not in self._marks:
            root: Any = self.idx.tree(file)
            self._marks[file] = Marks(root)
        return self._marks[file]


def _function_of(node: Any) -> Any | None:
    """The function that a node stands in."""
    around = node.parent
    while around is not None and around.type not in FUNCTIONS:
        around = around.parent
    return around


def _name_of(function: Any) -> str:
    """The name that a function is declared with, also as ``const setup = (app) => ...``; "" for none."""
    held = function if function.type != "arrow_function" else function.parent
    return tsast.txt(held.child_by_field_name("name")) if held is not None and held.type in (*FUNCTIONS, "variable_declarator") else ""


def _awaited(node: Any) -> Any:
    """The expression inside ``await x``, ``(x)`` and ``x as T``."""
    node = unwrap_expression(node)
    while node is not None and node.type == "await_expression":
        node = unwrap_expression(node.named_children[0] if node.named_children else None)
    return node


def _given_back(function: Any) -> list[Any]:
    """What a function returns, each way."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return [body] if body is not None else []
    out, todo = list[Any](), [body]
    while todo:
        for node in todo.pop().named_children:
            if node.type == "return_statement" and node.named_children:
                out.append(node.named_children[0])
            elif node.type not in FUNCTIONS and node.type not in CLASSES:
                todo.append(node)
    return out


def _key_of(pattern: Any, name: str) -> str | None:
    """ "" where a pattern is the name itself, the key that it takes in ``{ app }`` and ``{ server: app }``, None for anything deeper."""
    if pattern is None or pattern.type in NAMES:
        return "" if tsast.txt(pattern) == name else None
    for part in pattern.named_children if pattern.type == "object_pattern" else ():
        if part.type == "pair_pattern" and tsast.txt(part.child_by_field_name("value")) == name:
            return tsast.txt(part.child_by_field_name("key"))
        if part.type == "shorthand_property_identifier_pattern" and tsast.txt(part) == name:
            return name
    return None


def _taken_by(function: Any) -> Iterator[tuple[int, str, str, Any]]:
    """(which argument, name, the key of it that the name takes or "", default) for each name among the parameters of a function."""
    for nth, parameter in enumerate(parameters(function)):
        pattern = parameter.child_by_field_name("pattern") or parameter.child_by_field_name("left") or parameter
        default = parameter.child_by_field_name("value") or parameter.child_by_field_name("right")
        names = [pattern] if pattern.type in NAMES else pattern.named_children if pattern.type == "object_pattern" else []
        for one in names:
            name = tsast.txt(one.child_by_field_name("value") or one)
            if (key := _key_of(pattern, name)) is not None:
                yield nth, name, key, default


def _pattern(path: str) -> re.Pattern[str] | None:
    """The paths that an entry of ``exclude`` names, as path-to-regexp reads it: ``health``, ``users/:id``, ``.well-known{/*rest}``, and
    ``files/(.*)`` or ``files/*`` of the versions before. None for a part that is computed when the code runs, or in another syntax."""
    ways = list[str]()
    for form in routes.colon_forms("/" + path.strip("/"), _MOST_FORMS):
        parts = _WILD.split(form)
        if ANY in form or any(sign in text for text in parts[::2] for sign in "(){}\\"):
            return None
        wild = (".*" if part in ("(.*)", "*") else ".+" if part[0] in "*+" else "[^/]+" for part in parts[1::2])
        ways.append("".join(re.escape(text) + next(wild, "") for text in parts[::2]))
    return re.compile(f"(?:{'|'.join(ways)})/?", re.IGNORECASE)


# -- names, for the plug-in too ----------------------------------------------------------------------------------------


def versions(idx: TsIndex, file: str, node: Any) -> Versions:
    """``"1"``, ``["1", "2"]``, ``VERSION_NEUTRAL``."""
    if node is None:
        return None
    held = idx.value(file, node)
    each = [(held[0], c) for c in held[1].named_children if c.type != "comment"] if held and held[1].type == "array" else [(file, node)]
    return [_NEUTRAL if is_nests(idx, last(idx, at, one), "VERSION_NEUTRAL") else idx.text(at, one) for at, one in each]


def last(idx: TsIndex, fp: str, node: Any) -> tuple[str, Any]:
    """(file, expression) behind the constants that a name goes through, as far as they can be read."""
    found = (fp, unwrap_expression(node))
    for _ in range(_MOST_STEPS):
        more = idx.declared(*found) if found[1] is not None and found[1].type in (*NAMES, "member_expression") else None
        if more is None:
            break
        found = (more[0], unwrap_expression(more[1]))
    return found


def is_nests(idx: TsIndex, held: tuple[str, Any], name: str) -> bool:
    """Whether a name is one that a file imports from Nest."""
    binding = idx.module(held[0]).bindings.get(tsast.txt(held[1])) if held[1] is not None and held[1].type in NAMES else None
    return binding is not None and binding.imported == name and binding.module.startswith("@nestjs/")


def member_of(idx: TsIndex, held: tuple[str, Any], name: str) -> str | None:
    """``URI`` of ``VersioningType.URI``."""
    at, node = held
    if node is None or node.type != "member_expression" or not is_nests(idx, (at, node.child_by_field_name("object")), name):
        return None
    return tsast.txt(node.child_by_field_name("property"))


def class_at(idx: TsIndex, fp: str, node: Any) -> ClassAt | None:
    """The class that a name stands for: one of the file, or an imported one."""
    node = unwrap_expression(node)
    if node is None or node.type not in NAMES:
        return None
    name = tsast.txt(node)
    return idx.imported(fp, name) if name in idx.module(fp).bindings else (fp, name)
