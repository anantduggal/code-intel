"""Which files `go build` compiles, and which it compiles together, from the definitions in Go's own source (go1.27.5):
the platform names of `internal/syslist`, the tags of `go/build` (`Context.matchTag`) and its file-name rule
(`goodOSArchFile`).

A build with no `-tags` is asked about. What depends on the machine or the toolchain it runs on (the platform, a feature of
its processor, `unix`, `cgo`, the compiler, an experiment) is unknown here, not assumed. `test_go_builds.py` compares the
lists with an installed toolchain.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from functools import cache, reduce
from itertools import chain, compress, groupby, product, takewhile
from math import prod
from operator import or_
from pathlib import PurePosixPath

from pipeline.languages.cfamily_cond import DefaultBuild

# internal/syslist.KnownOS and KnownArch: "past, present, and future"; none is ever removed
KNOWN_OS = frozenset(
    "aix android darwin dragonfly freebsd hurd illumos ios js linux nacl netbsd openbsd plan9 solaris wasip1 windows zos".split()
)
KNOWN_ARCH = frozenset(
    "386 amd64 amd64p32 arm armbe arm64 arm64be loong64 mips mipsle mips64 mips64le mips64p32 mips64p32le ppc ppc64 "
    "ppc64le riscv riscv64 s390 s390x sparc sparc64 wasm".split()
)
# `go tool dist list`: the systems that Go builds for, each with its architectures
PORTS = {
    system: frozenset(archs.split())
    for system, archs in {
        "aix": "ppc64",
        "android": "386 amd64 arm arm64",
        "darwin": "amd64 arm64",
        "dragonfly": "amd64",
        "freebsd": "386 amd64 arm arm64",
        "illumos": "amd64",
        "ios": "amd64 arm64",
        "js": "wasm",
        "linux": "386 amd64 arm arm64 loong64 mips mips64 mips64le mipsle ppc64 ppc64le riscv64 s390x",
        "netbsd": "386 amd64 arm arm64",
        "openbsd": "386 amd64 arm arm64 ppc64 riscv64",
        "plan9": "386 amd64 arm",
        "solaris": "amd64",
        "wasip1": "wasm",
        "windows": "386 amd64 arm64",
    }.items()
}
# internal/syslist.UnixOS: the systems with the tag `unix`
UNIX_OS = frozenset("aix android darwin dragonfly freebsd hurd illumos ios linux netbsd openbsd solaris".split())
_LIKE = {"android": "linux", "illumos": "solaris", "ios": "darwin"}  # matchTag: the system whose tag it has as well


def _levels(arch: str, *values: str) -> dict[str, frozenset[str]]:
    """The settings of an architecture where each level has the tags of those before it as well."""
    return {value: frozenset(f"{arch}.{v}" for v in values[: i + 1]) for i, value in enumerate(values)}


def _kinds(arch: str, *values: str) -> dict[str, frozenset[str]]:
    """The settings of an architecture that exclude each other."""
    return {value: frozenset({f"{arch}.{value}"}) for value in values}


_ARM8 = _levels("arm64", *(f"v8.{n}" for n in range(10)))
_ARM9 = _levels("arm64", *(f"v9.{n}" for n in range(6)))
# internal/buildcfg: what `GO386`, `GOAMD64` and their like can be set to, and the tags `gogoarchTags` gives for it. A build
# always has one of them.
ARCH_SETTINGS: dict[str, dict[str, frozenset[str]]] = {
    "386": _kinds("386", "sse2", "softfloat"),
    "amd64": _levels("amd64", "v1", "v2", "v3", "v4"),
    "arm": _levels("arm", "5", "6", "7"),
    "arm64": _ARM8 | {v9: tags | _ARM8[f"v8.{min(n + 5, 9)}"] for n, (v9, tags) in enumerate(_ARM9.items())},  # v9.1 has v8.6
    **{arch: _kinds(arch, "hardfloat", "softfloat") for arch in ("mips", "mipsle", "mips64", "mips64le")},
    **{arch: _levels(arch, "power8", "power9", "power10") for arch in ("ppc64", "ppc64le")},
    "riscv64": _levels("riscv64", "rva20u64", "rva22u64", "rva23u64"),
    "wasm": {"": frozenset({"wasm.satconv", "wasm.signext"})},
}
_NO_SETTING = {"": frozenset[str]()}
_COMPILERS = frozenset({"gc", "gccgo"})
# the other tags matchTag answers from the machine or the toolchain; `boringcrypto` is an old name of an experiment
_HOST_TAGS = KNOWN_OS | KNOWN_ARCH | _COMPILERS | {"unix", "cgo", "boringcrypto"}
_BUILD_LINE = re.compile(r"//go:build\s+(.*)")
_OLD_BUILD_LINE = re.compile(r"//\s*\+build(?:\s+(.*))?")
# a file starts with comments and blank lines; its first word is `package`, and its imports come next
_HEAD = re.compile(r"\ufeff?((?:\s+|//[^\n]*|/\*.*?\*/)*)(?:package\s+(\w+))?", re.S)
_IMPORTS = re.compile(r"""(?:\s+|//[^\n]*|/\*.*?\*/|[;()]|import\b|(?:[\w.]+\s*)?(?:"[^"\n]*"|`[^`\n]*`))*+""", re.S)
_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_IMPORTED = re.compile(r"""//[^\n]*|/\*.*?\*/|["`]([^"`\n]*)["`]""", re.S)
_RELEASE = re.compile(r"go1\.(\d+)")
_TAG = re.compile(r"[\w.]+")
_PROGRAM = re.compile(r"program\.\d+")  # a tag that only `programs` gives
_INNER = re.compile(r"\(([^()]*)\)")
_MOST_BUILDS = 1 << 22  # bits to work with; a condition of that many tags is not worked out


def head_of(source: str) -> tuple[str, str, bool]:
    """What stands above the package clause, where Go looks for `//go:build` and for the generated-code marker, the
    package's name, and whether the file imports "C", which only a build with cgo compiles."""
    m = _HEAD.match(source)
    if m is None:
        return "", "", False
    imports = _IMPORTS.match(source, m.end())
    return m[1], m[2] or "", imports is not None and any(i[1] == "C" for i in _IMPORTED.finditer(imports[0]))


def imported_paths(source: str) -> list[str]:
    """The paths that a file imports."""
    m = _HEAD.match(source)
    imports = _IMPORTS.match(source, m.end()) if m is not None else None
    return [i[1] for i in _IMPORTED.finditer(imports[0]) if i[1]] if imports is not None else []


def _constraints(head: str) -> list[str]:
    """The build constraints above a package clause, as `go/build` finds them (`parseFileHeader`, `shouldBuild`): a
    `//go:build` line outside a `/* */` comment; without one the `// +build` lines, which hold together, but only those
    with nothing but `//` comments above and a blank line below."""
    lines = [line.strip() for line in _COMMENT.sub(lambda m: m[0] if m[0][1] == "/" else "/", head).split("\n")[:-1]]
    new = next(filter(None, map(_BUILD_LINE.fullmatch, lines)), None)
    if new is not None:
        return [new[1]]
    top = list(takewhile(lambda line: not line or line.startswith("//"), lines))
    while top and top[-1]:
        top.pop()
    return [_new_form(old[1] or "") for old in map(_OLD_BUILD_LINE.fullmatch, top) if old is not None]


def _new_form(old: str) -> str:
    """What stands after `// +build`, as `//go:build` says it: a space is an or, a comma an and
    (`constraint.parsePlusBuildExpr`)."""

    def term(written: str) -> str:
        name = written.removeprefix("!")
        return written if _TAG.fullmatch(name) else "ignore" if name in ("", written) or name[0] == "!" else "!ignore"

    return " || ".join(" && ".join(map(term, either.split(","))) for either in old.split()) or "ignore"


def is_read(path: str) -> bool:
    """Whether Go reads a file with the others of its folder: names that begin with "." or "_" are ignored (`go help packages`)."""
    return path.endswith(".go") and not path.rpartition("/")[2].startswith((".", "_"))


def build_condition(path: str, head: str, cgo: bool = False) -> str:
    """When Go compiles a file, by its name and what `head_of` says of it, as one build constraint; empty for always."""
    conditions = [*_constraints(head), *(["cgo"] if cgo else [])]
    parts = PurePosixPath(path).name.split(".")[0].removesuffix("_test").split("_")[1:]
    if len(parts) > 1 and parts[-2] in KNOWN_OS and parts[-1] in KNOWN_ARCH:
        conditions += parts[-2:]
    elif parts and parts[-1] in KNOWN_OS | KNOWN_ARCH:
        conditions.append(parts[-1])
    return " && ".join(f"({c})" for c in conditions)


def _feature_of(tag: str) -> str | None:
    """The architecture that a tag names a feature of: "any architecture features, in the form GOARCH.feature (for example,
    amd64.v2)" (`go help buildconstraint`). A newer Go may have more of them than ARCH_SETTINGS."""
    arch, dot, feature = tag.partition(".")
    return arch if dot and feature and arch in KNOWN_ARCH else None


def _is_host(tag: str) -> bool:
    return tag in _HOST_TAGS or tag.startswith("goexperiment.") or _feature_of(tag) is not None


def build_rank(condition: str, release: int = 0) -> int:
    """Whether a build with no tags compiles a file with this build_condition: 2 always, 1 when that depends on the
    machine or the toolchain, 0 never. ``release``: the N of the oldest Go 1.N the module allows (its `go` line)."""

    def tag(m: re.Match) -> str:
        name = m.group()
        required = _RELEASE.fullmatch(name)
        if required is not None:
            return "1" if int(required.group(1)) <= release else "__toolchain__"
        if _is_host(name):
            return "__host__"  # a reserved name: unknown to DefaultBuild
        return "0"  # any other tag holds only when `-tags` gives it

    holds = DefaultBuild({}).holds(re.sub(r"[\w.]+", tag, condition)) if condition else True
    return {True: 2, None: 1, False: 0}[holds]


@cache
def _tags(condition: str) -> frozenset[str]:
    return frozenset(_TAG.findall(condition))


@cache
def test_tags(condition: str, system: str, arch: str) -> tuple[str, ...]:
    """A compatible set of custom tags for the system that will run the test."""
    if not condition:
        return ()
    builds = _Builds((condition,), 0)
    if not builds.known:
        return ()
    platform = builds.of_port(system) if system in PORTS else builds.every
    enabled = builds.compiling(condition) & platform & builds._having.get(arch, builds.every)
    if not enabled or enabled & builds.plain:
        return ()
    added = []
    for tag in sorted(_tags(condition)):
        if not _is_host(tag) and _RELEASE.fullmatch(tag) is None:
            without = enabled & ~builds._having[tag]
            if without:
                enabled = without
            else:
                added.append(tag)
    return tuple(added)


class _Builds:
    """The builds that some conditions tell apart, a set of them being the bits of a number: each has one system, one
    architecture in one of its settings, one compiler, one Go release, one of the programs of a folder at most (see `programs`)
    and any choice of the other tags."""

    def __init__(self, conditions: tuple[str, ...], release: int) -> None:
        named = frozenset().union(*map(_tags, dict.fromkeys(conditions)))
        numbers = {int(m[1]) for tag in named if (m := _RELEASE.fullmatch(tag)) is not None}
        releases = sorted(numbers)  # each has the tags of those before it
        kinds: list[list[set[str]]] = [[{f"go1.{n}" for n in releases[:i]} for i in range(len(releases) + 1)]]
        if named & (KNOWN_OS | {"unix"}):
            kinds.append([{system, _LIKE.get(system, system)} | ({"unix"} if system in UNIX_OS else set()) for system in sorted(KNOWN_OS)])
        if named & KNOWN_ARCH or any(map(_feature_of, named)):
            told_apart = {(arch, tags & named) for arch in KNOWN_ARCH for tags in ARCH_SETTINGS.get(arch, _NO_SETTING).values()}
            kinds.append([{arch, *tags} for arch, tags in sorted(told_apart, key=lambda one: (one[0], sorted(one[1])))])
        if named & _COMPILERS:
            kinds.append([{compiler} for compiler in sorted(_COMPILERS)])
        programs = sorted(filter(_PROGRAM.fullmatch, named))
        kinds.append([set(), *({program} for program in programs)])
        others = sorted(named.difference(*chain.from_iterable(kinds)))
        kinds += [[set(), {tag}] for tag in others]
        self.known = prod(map(len, kinds)) <= _MOST_BUILDS
        if not self.known:
            return
        size = prod(map(len, kinds))
        self.every = (1 << size) - 1
        self._having: dict[str, int] = {}  # tag -> the builds that have it
        self._alone: dict[tuple[str, ...], list[int]] = {}  # see each_alone
        step = 1
        for choices in kinds:
            period = step * len(choices)
            again = self.every // ((1 << period) - 1)  # a one at the start of each period
            for i, tags in enumerate(choices):
                for tag in tags:
                    self._having[tag] = self._having.get(tag, 0) | (((1 << step) - 1) << (i * step)) * again
            step = period
        for tag in others:
            if arch := _feature_of(tag):  # one that ARCH_SETTINGS does not have
                self._having[tag] &= self._having[arch]
        self.allowed = self.every  # by a Go that is not older than the module's `go 1.N` line
        for n in releases:
            if n <= release:  # an older one may build the module all the same: before 1.21 that line was only advice
                self.allowed &= self._having[f"go1.{n}"]
        self.plain = self.allowed & ~reduce(or_, (self._having[tag] for tag in (*programs, *others) if not _is_host(tag)), 0)  # no `-tags`

    def each_alone(self, conditions: tuple[str, ...]) -> list[int]:
        """For each declaration of a name, the builds that have it and no other of them."""
        if conditions not in self._alone:
            each = [self.compiling(condition) for condition in conditions]
            once = _one_of(each)
            self._alone[conditions] = [once & one for one in each]
        return self._alone[conditions]

    def of_system(self, system: str) -> int:
        """The builds for a system, without those of another one that has its tag as well."""
        others = (self._having.get(other, 0) for other, like in _LIKE.items() if like == system)
        return self._having.get(system, 0) & ~reduce(or_, others, 0)

    def of_port(self, system: str) -> int:
        """The builds that Go has for a system, on its architectures; as far as the conditions tell the two apart."""
        on = [self._having[arch] for arch in PORTS[system] if arch in self._having]
        return (self.of_system(system) if system in self._having else self.every) & (reduce(or_, on) if on else self.every)

    def compiling(self, condition: str) -> int:
        """The builds that compile a file with this condition."""
        parts: list[int] = []

        def worked_out(m: re.Match) -> str:
            parts.append(self._flat(m[1], parts))
            return f"#{len(parts) - 1}"

        while (shorter := _INNER.sub(worked_out, condition)) != condition:
            condition = shorter
        return self._flat(condition, parts) if condition else self.every

    def _flat(self, condition: str, parts: list[int]) -> int:
        """A condition without parentheses: `#2` stands for the third of ``parts``."""
        found = 0
        for either in condition.split("||"):
            both = self.every
            for term in either.split("&&"):
                name = term.replace("!", "").strip()
                having = parts[int(name[1:])] if name[:1] == "#" else self._having.get(name, 0)
                both &= having if term.count("!") % 2 == 0 else self.every & ~having
            found |= both
        return found


def _one_of(sets: list[int]) -> int:
    """The builds in exactly one of the sets."""
    once = more = 0
    for builds in sets:
        more |= once & builds
        once |= builds
    return once & ~more


def programs(files: Sequence[tuple[str, int, Set[str]]]) -> list[str]:
    """The build_condition of each file of a package, given with its build_rank and the names it declares, where a file has a
    `main` beside another program. One that only `-tags` compiles, or that no build can have beside the `main` of another
    file, is a program of its own (`go run gen.go`): it has a build for itself, without the files that declare one of its
    names or that a build compiles more surely. Of several, one that a build compiles more surely than all the others is
    the package's."""
    mains = [i for i, (_condition, _rank, names) in enumerate(files) if "main" in names]

    def beside(i: int, j: int) -> bool:
        return possible(((0, (files[i][0],)), (0, (files[j][0],))))

    alone = {
        i: f"program.{i}" for i in mains if not files[i][1] or any(files[j][1] >= files[i][1] for j in mains if j != i and beside(i, j))
    }
    out = []
    for i, (condition, rank, names) in enumerate(files):
        is_own = [alone[i]] if i in alone else [f"!{tag}" for j, tag in alone.items() if names & files[j][2] or rank > files[j][1]]
        out.append(" && ".join([*([f"({condition})"] if condition else []), *is_own]) if is_own else condition)
    return out


@cache
def together(condition: str, chosen: str, declared: tuple[str, ...]) -> bool:
    """Whether a build that has the ``chosen`` declaration of a name, of all those ``declared``, can compile a file."""
    builds = _Builds((condition, chosen, *declared), 0)
    if not builds.known or not (valid := _one_of([builds.compiling(c) for c in declared]) & builds.compiling(chosen)):
        return True
    return bool(valid & builds.compiling(condition))


@cache
def compiled_beside(condition: str, others: tuple[str, ...]) -> bool | None:
    """Whether the builds that compile a file compile one of some others as well: all of them, none, or only some (None)."""
    builds = _Builds((condition, *others), 0)
    if not builds.known:
        return None
    own = builds.compiling(condition)
    both = own & reduce(or_, map(builds.compiling, others), 0)
    return both == own if both in (0, own) else None


@dataclass(frozen=True)
class Taken:
    """Where builds without `-tags` had a name before a change, and have it no more."""

    systems: tuple[str, ...]  # none where the conditions tell no systems apart
    left: tuple[str, ...]  # the systems of which every build still has it
    whole: bool  # each of the systems has it in no build now


@cache
def taken_away(before: tuple[str, ...], after: tuple[str, ...], promised: tuple[str, ...] = ("",), release: int = 0) -> Taken | None:
    """What became of a name, by the build_condition of each of its declarations; ``promised``: of those that count alone;
    ``release``: the N of the oldest Go 1.N that the module allows."""
    builds = _Builds((*before, *after, *promised), release)
    if not builds.known:
        return None
    each_system = {system: builds.of_port(system) for system in PORTS}
    had, has, counts = (reduce(or_, map(builds.compiling, each), 0) & builds.plain for each in (before, after, promised))
    lost = had & counts & ~has & reduce(or_, each_system.values())
    return _taken(each_system, lost, has) if lost else None


def _taken(each_system: Mapping[str, int], lost: int, has: int) -> Taken:
    told_apart = len(set(each_system.values())) > 1
    systems = tuple(system for system, own in each_system.items() if told_apart and own & lost)
    left = tuple(system for system, own in each_system.items() if told_apart and own & has and not own & lost)
    return Taken(systems, left, not any(each_system[system] & has for system in systems))


@cache
def replaced(before: tuple[str, ...], after: tuple[str, ...], file: str, release: int = 0) -> dict[tuple[int, int], Taken | None]:
    """Which declaration of a name builds of a file had before a change, and which they have now, by the build_condition of each: each such
    pair with the builds in which it is so, None for every build of the file that had one. All pairs where the conditions say too much."""
    builds = _Builds((*before, *after, file), release)
    if not builds.known:
        return dict.fromkeys(product(range(len(before)), range(len(after))))
    had, has, own = builds.each_alone(before), builds.each_alone(after), builds.compiling(file)
    own = own & builds.plain or own  # one that only `-tags` compiles
    each_system = {system: builds.of_port(system) & own for system in PORTS}
    rest = own & reduce(or_, had, 0) & (reduce(or_, each_system.values()) or own)
    out: dict[tuple[int, int], Taken | None] = {}
    for (i, was), (j, now) in product(enumerate(had), enumerate(has)):
        if both := was & now & rest:
            out[i, j] = None if both == rest else _taken(each_system, both, rest & ~both)
    return out


def meant(caller: str, declared: tuple[str, ...], release: int = 0) -> tuple[int | None, tuple[int, ...]]:
    """Which declaration of a name a file means, when several files each have one, all given by their build_condition:
    the one that is certain, if one is, and every one that is possible. A build that has two does not compile, so it is
    none; a plain build decides where there is one with the file."""
    likely, possible = _worked_out(caller, declared, release)
    return likely[0] if len(likely) == 1 else None, possible


def compiled_with(caller: str, declared: tuple[str, ...], release: int = 0) -> tuple[int, ...]:
    """Those of the declarations that count for a file, as far as a plain build decides."""
    likely, possible = _worked_out(caller, declared, release)
    return likely or possible


@cache
def _worked_out(caller: str, declared: tuple[str, ...], release: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The declarations a deciding build may have with a file, and those any build may have."""
    builds = _Builds((caller, *declared), release)
    if not builds.known:
        return (), tuple(range(len(declared)))
    return _decided(builds, builds.compiling(caller), builds.each_alone(declared))


def _decided(builds: _Builds, own: int, having: list[int], real: list[bool] | None = None) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Of some things, by the builds that have each: those that a deciding build of a file has, and those any of its builds
    has. ``own``: the builds that compile the file; ``real``: which of the things are declarations."""
    found = reduce(or_, compress(having, real), 0) if real is not None and any(real) else reduce(or_, having, 0)
    if not own & found:  # `go run gen.go` compiles that file whatever it asks for, and what it imports by the plain rules
        own = builds.plain
    deciding = own & builds.plain or own & builds.allowed or own
    if not deciding & found:  # the plain build has the file but not the name: only a build with the name compiles
        deciding = own & found
    every = tuple(range(len(having)))
    return tuple(i for i in every if deciding & having[i]), tuple(i for i in every if own & having[i]) or every


#: Declarations that something depends on: which one of those of a name (-1: any), and the build_condition of each.
Way = tuple[tuple[int, tuple[str, ...]], ...]


@dataclass(frozen=True)
class Candidate:
    """Something that a selector may mean, in the builds that have the declarations on the way to it."""

    depth: int
    place: int  # the embedded field it comes with; two places at one depth are ambiguous (Go spec, "Selectors")
    way: Way
    twice: bool = False  # the place is there more than once
    absent: bool = False  # that there is nothing: a build with a real one counts first


def _going(builds: _Builds, way: Way) -> int:
    """The builds in which a way exists."""
    going = builds.every
    for i, conditions in way:
        alone = builds.each_alone(conditions)
        going &= alone[i] if i >= 0 else reduce(or_, alone)
    return going


@cache
def possible(way: Way) -> bool:
    """Whether a build has all the declarations of a way."""
    builds = _Builds(tuple(condition for _i, conditions in way for condition in conditions), 0)
    return not builds.known or _going(builds, way) != 0


#: The types met on the way to some candidates: the way to each, and the build_condition of each of its declarations.
Needed = tuple[tuple[Way, tuple[str, ...]], ...]


def _named(found: tuple[Candidate, ...], needed: Needed) -> list[str]:
    """The conditions that decide between candidates."""
    conditions = [condition for one in found for _i, conditions in one.way for condition in conditions]
    conditions += (condition for way, declared in needed for each in (declared, *(c for _i, c in way)) for condition in each)
    return conditions


def _having(builds: _Builds, found: tuple[Candidate, ...], needed: Needed) -> tuple[list[int], int]:
    """The builds in which a selector means each of the candidates, nearest first, and all that compile. A build with the
    way to a type and not the type does not."""
    having, compiling = [], builds.every
    for way, declared in needed:
        there = reduce(or_, builds.each_alone(declared))
        compiling &= ~_going(builds, way) | there if there else compiling
    open_to = compiling
    for _depth, level in groupby(found, key=lambda one: one.depth):
        places: dict[int, int] = {}
        here, twice = [], 0
        for one in level:
            going = _going(builds, one.way) & open_to & ~places.get(one.place, 0)  # an interface may ask for a method twice
            places[one.place] = places.get(one.place, 0) | going
            here.append(going)
            twice |= going if one.twice else 0
        once = _one_of(list(places.values())) & ~twice
        having += [going & once for going in here]
        open_to &= ~reduce(or_, places.values())
    return having, compiling


@cache
def nearest(
    caller: str | None, found: tuple[Candidate, ...], needed: Needed = (), release: int = 0
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Which of the candidates, nearest first, a selector means: in the deciding builds of a file, and in any of its builds;
    ``caller`` None: in any build at all."""
    builds = _Builds((caller or "", *_named(found, needed)), release)
    if not builds.known:
        return (), tuple(range(len(found)))
    having, compiling = _having(builds, found, needed)
    if caller is None:
        everywhere = tuple(i for i, going in enumerate(having) if going)
        return everywhere, everywhere
    return _decided(builds, builds.compiling(caller) & compiling, having, [not one.absent for one in found])


@cache
def in_one_build(
    selectors: tuple[tuple[tuple[Candidate, ...], Needed, tuple[bool, ...]], ...], there: Way
) -> tuple[tuple[int, ...], ...] | None:
    """For several selectors, each with its candidates and which of them will do: those that a build has in which there is one
    for every selector, and ``there`` too; None if no build is like that."""
    every = tuple(tuple(compress(range(len(will_do)), will_do)) for _found, _needed, will_do in selectors)
    named = [condition for found, needed, _will_do in selectors for condition in _named(found, needed)]
    named += (condition for _i, conditions in there for condition in conditions)
    builds = _Builds(tuple(named), 0)
    if not builds.known:
        return every
    going, having = _going(builds, there), []
    for (found, needed, _will_do), chosen in zip(selectors, every, strict=True):
        each, _compiling = _having(builds, found, needed)
        having.append(each)
        going &= reduce(or_, (each[i] for i in chosen), 0)
    return tuple(tuple(i for i in chosen if each[i] & going) for each, chosen in zip(having, every, strict=True)) if going else None
