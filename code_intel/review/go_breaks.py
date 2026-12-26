"""What a change takes away from others who import a Go package: a name of the package, or a field or method of one of its types.

Both sides are read with :mod:`pipeline.languages.go_surface`, so a name that moved to another file of the package, or that a type
now has through one it embeds, is still there; and a type loses what an embedded one loses, wherever that one is declared.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.go_changed import Change, Compared
from code_intel.review.go_release import GoReleases, embeds, in_words, unread
from code_intel.review.model import Finding
from pipeline.languages.go_build import Taken, taken_away
from pipeline.languages.go_surface import Member, Members, Package, Place, Surface

if TYPE_CHECKING:
    from collections.abc import Iterator

    from code_intel.review.checks import Context, Index
    from code_intel.review.go_uses import TwoSides
    from code_intel.review.judges import SideFiles
    from code_intel.review.sources import Snapshot

_TYPES = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS)


@dataclass
class _Break:
    """Names that go together: the members of one type, or the constants of one group."""

    place: Place
    folder: str  # of the package that others import
    names: list[str] = field(default_factory=list)  # `Total` of a package, `Order.Total` of a type
    members: int = 0  # that go with a type
    through: list[str] = field(default_factory=list)  # the other types that lose the same, as they embed this one
    where: str = ""  # in words, where not every build loses it
    package: bool = False  # the package itself: its name before and after
    module: str = ""  # that whole packages were released in, and belong to no more: ``names`` are their import paths
    given_by: str = ""  # what gives others a value of a type that they cannot name


@dataclass(frozen=True)
class _Lost:
    member: Member
    doubt: str = ""  # why the type may still have it; "" for none
    where: str = ""  # in words, where not every build loses it


@dataclass(frozen=True)
class _Another:
    """A name that stays and is something else now."""

    place: Place  # in the head
    folder: str
    name: str
    change: Change
    was: str = ""  # as the release has it written
    now: str = ""
    where: str = ""  # in words, where not every build has the change


def where_taken(taken: Taken) -> str:
    """In words, where a name is gone that other builds still have."""
    if not taken.systems:
        return " in some builds"
    if len(taken.left) < len(taken.systems) > 3:
        said = f"every system but {in_words(taken.left)}" if taken.left else "every system"
    else:
        said = in_words(taken.systems)
    return f" on {said}" if taken.whole else f" in some builds for {said}"


def _surface(snap: Snapshot | SideFiles) -> Surface:
    """What a side has in no commit, as a `vendor` folder that git ignores, is in its folder alone, where it has one."""
    return Surface(snap.root if snap.root is not None and snap.root.exists() else None, snap.files, snap.source)


def sides(ctx: Context | TwoSides) -> tuple[Surface, Surface]:
    """The Go packages before and after the change, each read once."""
    if ctx.go_sides is None:
        ctx.go_sides = _surface(ctx.base), _surface(ctx.head)
    return ctx.go_sides


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _changed(ctx: Context) -> list[str]:
    """The Go files of the project that the change touches: added lines can take a name away as well, as `/*` does."""
    return [path for fd in ctx.diff.files if (path := fd.old_path) is not None and path.endswith(".go") and path in ctx.bix.walked]


def _changes_modules(ctx: Context) -> bool:
    return any((fd.new_path or fd.old_path or "").rpartition("/")[2] == "go.mod" for fd in ctx.diff.files)


class _Removed:
    def __init__(self, ctx: Context, releases: GoReleases) -> None:
        self.ctx, self.releases = ctx, releases
        self.base, self.head = sides(ctx)
        self.unsettled: dict[str, set[tuple[str, str]]] = defaultdict(
            set
        )  # why it cannot be said whether others lose it -> folder and name
        self.files = frozenset(ctx.base.files)
        self.moved = {fd.old_path for fd in ctx.diff.files if fd.old_path and fd.new_path and _folder(fd.old_path) != _folder(fd.new_path)}
        self.breaks: list[_Break] = []
        self._told: dict[tuple[tuple[str, str], str, str], _Break] = {}  # a member, by the type that declares it
        self._of: dict[tuple[str, str, str], _Break] = {}  # what a type loses

    def find(self) -> list[_Break]:
        todo = []
        left = self._packages_that_left()
        for folder in sorted({_folder(path) for path in _changed(self.ctx)} - left):
            before, after = self.base.package(folder), self.head.package(folder)
            self._names(folder, before, after)
            self._names_of_some_builds(folder, before, after)
            if before.clause is not None and after.name and before.name != after.name and self._is_promised(before.clause.path, ""):
                self.breaks.append(_Break(before.clause, folder, [before.name, after.name], package=True))
            todo += [
                (folder, name) for name in before.names if name in after.names and (before.members.get(name) or before.links.get(name))
            ]
            todo += [(folder, name) for name in before.members if "." in name and self._still_holds(after, name)]
            todo += [
                (folder, name) for name in self.base.given(before) if name not in after.names and self._called_now(folder, name) != name
            ]
        seen = set(todo)
        losing = []
        while todo:
            folder, name = todo.pop(0)
            if lost := self._lost_members(folder, name):
                losing.append((folder, name, lost))
                more = sorted(each for each in self._users_elsewhere(folder, name) if each not in seen)
                seen.update(more)
                todo += more
        # the type that declares a member before those that have it from there
        for own in (True, False):
            for folder, name, lost in losing:
                self._members(folder, name, {m: one for m, one in lost.items() if (one.member.of == (folder, name)) == own})
        return self.breaks

    def changed(self) -> list[_Another]:
        """The names that stay and are something else now, for whoever has the release that promised them."""
        out: list[_Another] = []
        compared = Compared(self.base, self.head)
        for folder in sorted({_folder(path) for path in _changed(self.ctx)}):
            before, after = self.base.package(folder), self.head.package(folder)
            for name in (each for each in before.names if each in after.names):
                if name[:1].isupper():
                    out += self._another(compared, folder, name, (folder, name))
                has = self.head.members(after, name).found
                for member, found in self.base.members(before, name).found.items():
                    if member[:1].isupper() and member in has and found.of == (folder, name):
                        out += self._another(compared, folder, f"{name}.{member}", (folder, name), member)
                out += self._asks_for_more(compared, folder, name)
        return out

    def _another(self, compared: Compared, folder: str, name: str, of: tuple[str, str], member: str = "") -> Iterator[_Another]:
        for change, builds in compared.changes(folder, name):
            at, seen = next(((at, f"{own}.{member}" if member else own) for at, own in self._as_others_have_it(of, member)), ("", ""))
            if not seen:
                continue
            released = self.releases.released(self._home(at, seen).path, seen)
            if not any(Compared(released, self.head).changes(at, seen)):
                continue  # as it was released: an earlier change had made it something else
            having, without = compared.only(folder, name, builds)
            taken = taken_away(having, without, release=self.head.oldest_go(folder)) if without else None
            was, now = (_place(side, at, seen) for side in (released, self.head))
            yield _Another(now, at, seen, change, released.written_at(was), self.head.written_at(now), where_taken(taken) if taken else "")

    def _asks_for_more(self, compared: Compared, folder: str, name: str) -> Iterator[_Another]:
        more, elsewhere = compared.asks_for_more(folder, name)
        if not more or not any(own == name for _at, own in self._as_others_have_it((folder, name), "")):
            return
        if elsewhere:
            self.unsettled[embeds(f"`{name}`", elsewhere)].add((folder, name))
            return
        since = Compared(self.releases.released(self._home(folder, name).path, name), self.head).asks_for_more(folder, name)[0]
        if more := [each for each in more if each in since]:
            shown = ", ".join(f"`{each}`" for each in more[:5]) + (", …" if len(more) > 5 else "")
            change = Change(f"asks for {len(more)} more method{'s' if len(more) > 1 else ''}: {shown}", True)
            place = self.head.members(self.head.package(folder), name).found[more[0]].place
            own = place if place.path in self.ctx.head.files else self.head.package(folder).names[name]
            yield _Another(own, folder, name, change)

    def _as_others_have_it(self, of: tuple[str, str], member: str) -> Iterator[tuple[str, str]]:
        """The types, the one that declares a member first, by which others have it: by its name, or as one that they can name embeds it."""
        todo, seen = [of], {of}
        while todo:
            folder, name = todo.pop(0)
            package = self.base.package(folder)
            if name[:1].isupper() or name in self.base.given(package):
                if self._is_promised(self._home(folder, name).path, f"{name}.{member}" if member else name):
                    yield folder, name
            if member:
                more = [each for each in sorted(self._users_elsewhere(folder, name)) if each not in seen]
                seen.update(more)
                todo += [(at, own) for at, own in more if self.base.members(self.base.package(at), own).found.get(member) is not None]

    def _home(self, folder: str, name: str) -> Place:
        return self.base.package(folder).names[name.partition(".")[0]]

    def _packages_that_left(self) -> set[str]:
        """The folders that have a go.mod of their own now, or one between them and that of their module: who asks for that module has
        their packages no more (go.dev/ref/mod, "Modules, packages, and versions"), unless it asks for the new one itself."""
        left: set[str] = set()
        for path, folder in sorted(self.head.modules.items(), key=lambda item: item[1]):
            module = self.base.module_around(folder)
            if module is None or folder in self.base.modules.values() or module not in self.head.modules.values():
                continue
            gone = set(self.head.folders_of(folder)) & set(self.base.folders_of(module))
            left |= gone
            if path in self.head.requires(module):
                continue
            named = next(name for name, at in self.base.modules.items() if at == module)
            clauses = {each: clause for each in sorted(gone) if (clause := self.base.package(each).clause) is not None}
            if promised := [each for each, clause in clauses.items() if self._is_promised(clause.path, "")]:
                names = ["/".join(filter(None, (named, each[len(module) :].strip("/")))) for each in promised]
                self.breaks.append(_Break(Place(f"{folder}/go.mod", 1, 1), promised[0], names, module=named))
        return left

    def _still_holds(self, after: Package, name: str) -> bool:
        """Whether others can still read a field `Config.DB`, whose struct has no name of its own, and what holds it."""
        of, _, member = name.rpartition(".")
        if not of:
            return name in after.names
        return member[:1].isupper() and member in self.head.members(after, of).found and self._still_holds(after, of)

    def _called_now(self, folder: str, name: str) -> str:
        """The name in the head of a type that is gone by its name, and that others were given without export: what gave it gives
        another one now, and one alone."""
        before, after = self.base.package(folder), self.head.package(folder)
        if name in after.names or name[:1].isupper() or "." in name:
            return name
        now = {each for giver, given in before.gives.items() if name in given for each in after.gives.get(giver, set()) - given}
        return now.pop() if len(now) == 1 else name

    def _names(self, folder: str, before: Package, after: Package) -> None:
        groups: dict[tuple[str, int], _Break] = {}
        for name, place in (before.unreadable | before.names).items():
            if name in after.names or not name[:1].isupper() or not self._is_promised(place.path, name):
                continue
            if name in after.unreadable or name not in before.names:
                why = unread(after.unreadable[name]) if name in after.unreadable else f"{unread(place)} before the change"
                self.unsettled[why].add((folder, name))
                continue
            one = groups.setdefault((place.path, 0 if place.path in self.moved else place.group), _Break(place, folder))
            one.names.append(name)
            if name in before.members or name in before.links:
                one.members += sum(member[:1].isupper() for member in self.base.members(before, name).found)
        self.breaks += groups.values()

    def _names_of_some_builds(self, folder: str, before: Package, after: Package) -> None:
        by_file: dict[tuple[str, str], _Break] = {}
        for name in before.names:
            if name in after.names and name[:1].isupper() and (some := self._some_builds(folder, name)):
                where, place = some
                by_file.setdefault((place.path, where), _Break(place, folder, where=where)).names.append(name)
        self.breaks += by_file.values()

    def _some_builds(self, folder: str, name: str) -> tuple[str, Place] | None:
        """Where a name that is still there is gone for some builds, and the declaration that they had."""
        had, has = (side.package(folder).builds.get(name, {}) for side in (self.base, self.head))
        oldest = self.head.oldest_go(folder)
        if (
            had.keys() <= has.keys()
            or (taken := taken_away(tuple(had), tuple(has), release=oldest)) is None
            or not self._is_promised(next(iter(had.values())).path, name)
        ):
            return None
        promised = self.releases.builds(next(iter(had.values())).path, name)
        if (taken := taken_away(tuple(had), tuple(has), promised, oldest)) is None:
            return None
        return where_taken(taken), next(
            place for condition, place in had.items() if taken_away((condition,), tuple(has), promised, oldest) is not None
        )

    def _lost_members(self, folder: str, name: str) -> dict[str, _Lost]:
        """The members that others can use on a value of the type in the base, and not in the head."""
        had, has = (
            self.base.members(self.base.package(folder), name),
            self.head.members(self.head.package(folder), self._called_now(folder, name)),
        )
        hidden = {word: Member(place, (folder, name)) for word, place in had.unreadable.items()}
        lost = {}
        for m, found in (hidden | had.found).items():
            if not m[:1].isupper() or m in has.found:
                continue
            if has.elsewhere:
                doubt = embeds(f"`{name}`", has.elsewhere)
            elif m in has.unreadable:
                doubt = unread(has.unreadable[m])
            else:
                doubt = "" if m in had.found else f"{unread(found.place)} before the change"
            lost[m] = _Lost(found, doubt)
        return lost | self._lost_by_some_builds(folder, name, had, has)

    def _lost_by_some_builds(self, folder: str, name: str, had: Members, has: Members) -> dict[str, _Lost]:
        lost, package = {}, self.head.package(folder)
        for m, found in had.found.items():
            if not m[:1].isupper() or m not in has.found or not found.of == has.found[m].of == (folder, name):
                continue
            if (some := self._some_builds(folder, f"{name}.{m}")) and not self.head.is_given(package, name, m):
                lost[m] = _Lost(Member(some[1], found.of, found.with_receiver), where=some[0])
        return lost

    def _users_elsewhere(self, folder: str, name: str) -> set[tuple[str, str]]:
        """The types of the project that may embed this one, by the links of the graph to it. Those of its own folder are looked at."""
        ix: Index = self.ctx.bix
        ids = [n.id for kind in _TYPES for n in ix.by_qual.get((name, str(kind)), []) if _folder(n.file_path) == folder]
        folders = {_folder(ix.file_of(e.source_id)) for sid in ids for e in ix.incoming.get(sid, ()) if e.type != EdgeType.IMPORTS}
        out = set()
        for each in folders | {folder}:
            package = self.base.package(each)
            still = self.head.package(each).names
            out |= {(each, user) for user, links in package.links.items() if user in still and any(link.name == name for link in links)}
        return out

    def _members(self, folder: str, name: str, lost: dict[str, _Lost]) -> None:
        of = name.partition(".")[0]  # `Config` of the field `Config.DB`
        given_by = "" if of[:1].isupper() else self.base.given(self.base.package(folder)).get(of, "")
        if not lost or not (of[:1].isupper() or given_by):
            return
        home = self.base.package(folder).names[of]
        for member, one in sorted(lost.items(), key=lambda item: (item[1].member.place.path, item[1].member.place.line)):
            found = one.member
            if not self._is_promised(home.path, f"{name}.{member}"):
                continue
            if one.doubt:
                self.unsettled[one.doubt].add((folder, f"{name}.{member}"))
                continue
            told = self._told.get((found.of, member, one.where))
            if told is not None:
                if name not in told.through:
                    told.through.append(name)
                continue
            mine = self._of.get((folder, name, one.where))
            if mine is None:
                place = found.place if one.where else self._where(folder, name, member, found)
                mine = self._of[folder, name, one.where] = _Break(place, folder, where=one.where, given_by=given_by)
                self.breaks.append(mine)
            mine.names.append(f"{name}.{member}")
            self._told[found.of, member, one.where] = mine

    def _where(self, folder: str, name: str, member: str, found: Member) -> Place:
        """The line that took it away: of the member itself, or where the type embedded the one that still has it."""
        at, owner = found.of
        if found.place.path in self.files and member not in self.head.package(at).members.get(owner, ()):
            return found.place
        before, after = self.base.package(folder), self.head.package(folder)
        return next(
            (link.place for link in before.links.get(name, ()) if link not in after.links.get(name, ())),
            before.names[name.partition(".")[0]],
        )

    def _is_promised(self, path: str, name: str) -> bool:
        """Whether a release of its module promised others that the name stays. That another module could import it is no promise yet."""
        promised = self.releases.promised(path, name)
        if promised is None:
            self.unsettled[self.releases.unknown].add((_folder(path), name))
        return bool(promised)


def removed_from_go(ctx: Context) -> list[Finding]:
    """One finding per break: a type with all that goes with it, the members that one type loses, the constants of one group."""
    if ctx.base.repo is None or not (_changed(ctx) or _changes_modules(ctx)):
        return []
    releases = GoReleases(ctx.base.repo, ctx.base.sha, ctx.head.sha, lambda path: ctx.head.source(path).decode(errors="replace"))
    removed = _Removed(ctx, releases)
    out = [_finding(ctx, each, releases) for each in removed.find()] + [_is_another(ctx, each, releases) for each in removed.changed()]
    ctx.unsettled_in_go = {why: len(names) for why, names in removed.unsettled.items()}
    return out


def _place(side: Surface, folder: str, name: str) -> Place:
    of, _, member = name.rpartition(".")
    package = side.package(folder)
    return side.members(package, of).found[member].place if of else package.names[name]


def _is_another(ctx: Context, one: _Another, releases: GoReleases) -> Finding:
    node = next((n for n in ctx.hix.by_file.get(one.place.path, ()) if n.id.rsplit(":", 2)[1] == one.name), None)
    sid = node.id if node is not None else f"{one.place.path}:{one.name}:{NodeKind.METHOD if '.' in one.name else NodeKind.CONSTANT}"
    release = releases.having[one.folder, one.name]
    if one.was:
        breaks = "Code outside this repository that uses it stops compiling." if one.change.breaks_use else one.change.still
        message = f"{release} has `{one.was}`, and now it is `{one.now}`. {breaks}"
    else:
        message = f"{release} has it without. A type outside this repository that fits the interface does not fit it any more."
    return Finding(
        rule="public-api-break",
        severity="warning" if one.change.breaks_use else "info",
        confidence=0.8,
        title=f"public `{one.name}` {one.change.says}{one.where}",
        message=message,
        path=one.place.path,
        line=one.place.line,
        side="RIGHT",
        symbol=sid,
        facts={
            "callers": ctx.hix.fan_in(sid),
            "public_reason": "a release of its module has it",
            "members": 0,
            "names": [one.name],
            "was": one.was,
            "now": one.now,
        },
        suggestion="Add a new name beside the old one, or note the break in the changelog.",
        tags=["breaking"] if one.change.breaks_use else [],
    )


def _finding(ctx: Context, gone: _Break, releases: GoReleases) -> Finding:
    path, first, several = gone.place.path, gone.names[0], len(gone.names) > 1
    if gone.package:
        return _renamed_package(ctx, gone, releases)
    if gone.module:
        return _left_the_module(gone, releases)
    node = next((n for n in ctx.bix.by_file.get(path, ()) if n.id.rsplit(":", 2)[1] == first), None)
    sid = node.id if node is not None else f"{path}:{first}:{NodeKind.METHOD if '.' in first else NodeKind.CONSTANT}"
    of = first.rpartition(".")[0]
    shown = ", ".join(f"`{name.rpartition('.')[2]}`" for name in gone.names[:5]) + (", …" if len(gone.names) > 5 else "")
    if several:
        left = " from their package" if path in {fd.old_path for fd in ctx.diff.files if fd.new_path not in (None, path)} else ""
        title = (
            f"public `{of}` lost {len(gone.names)} members{gone.where}: {shown}"
            if of
            else f"public {shown} were removed{gone.where or left}"
        )
    elif sid in ctx.renamed and not gone.where:
        title = f"public `{first}` was renamed to `{ctx.hix.symbols[ctx.renamed[sid]].name}`"
    else:  # moved: another package has a function of that name, which need not be this one
        title = f"public `{first}` was removed{gone.where or (' from its package' if sid in ctx.moved and not of else '')}"
    with_it = f" Its {gone.members} public member(s) go with it." if gone.members else ""
    with_it += f" Others are given a `{of}` by `{gone.given_by}`." if gone.given_by else ""
    also = f" {in_words([f'`{name}`' for name in gone.through])} had it from there, too." if gone.through else ""
    return Finding(
        rule="public-api-break",
        severity="warning",
        confidence=0.8,
        title=title,
        message=(
            f"{shown if several else f'`{first}`'} {'are' if several else 'is'} public API: {releases.having[gone.folder, first]} "
            f"has {'them' if several else 'it'}, and code outside this repository that uses {'them' if several else 'it'} "
            f"breaks.{with_it}{also}"
        ),
        path=path,
        line=gone.place.line,
        side="LEFT",
        symbol=sid,
        facts={
            "callers": ctx.bix.fan_in(sid),
            "public_reason": "a release of its module has it",
            "members": gone.members,
            "names": gone.names,
        },
        suggestion="Keep a deprecated alias for a release, and note the break in the changelog.",
        tags=["breaking"],
    )


def _renamed_package(ctx: Context, gone: _Break, releases: GoReleases) -> Finding:
    before, after = gone.names
    path = gone.place.path
    return Finding(
        rule="public-api-break",
        severity="warning",
        confidence=0.8,
        title=f"public package `{before}` was renamed to `{after}`",
        message=(
            f"{releases.having[gone.folder, '']} has it as `{before}`. The import path stays, but code outside this repository says "
            f"`{before}.Name` after an import without a name of its own, and that breaks."
        ),
        path=path,
        line=gone.place.line,
        side="LEFT",
        symbol=f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}",
        facts={"callers": 0, "public_reason": "a release of its module has it", "members": 0, "names": gone.names},
        suggestion="Keep the old name, or note the break in the changelog.",
        tags=["breaking"],
    )


def _left_the_module(gone: _Break, releases: GoReleases) -> Finding:
    several = len(gone.names) > 1
    shown = ", ".join(f"`{name}`" for name in gone.names[:5]) + (", …" if len(gone.names) > 5 else "")
    return Finding(
        rule="public-api-break",
        severity="warning",
        confidence=0.8,
        title=f"public package{'s' if several else ''} {shown} left the module `{gone.module}`",
        message=(
            f"{releases.having[gone.folder, '']} of `{gone.module}` has {'them' if several else 'it'}. With this go.mod {'they belong' if several else 'it belongs'} to "
            f"another module, so code outside this repository that imports {'one of them' if several else 'it'} and takes the next version of `{gone.module}` finds no "
            f"module that provides {'the package' if several else 'it'}."
        ),
        path=gone.place.path,
        line=gone.place.line,
        side="RIGHT",
        symbol=f"{gone.place.path}:go.mod:{NodeKind.FILE}",
        facts={"callers": 0, "public_reason": "a release of its module has it", "members": 0, "names": gone.names},
        suggestion=f"Release the new module and require it in the go.mod of `{gone.module}`, or note the break in the changelog.",
        tags=["breaking"],
    )
