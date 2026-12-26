"""Version-four repeated-code suggestions from the review's two snapshots."""

from __future__ import annotations

import difflib
import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, TypedDict

from code_intel.constants import CAN_BE_RUN, EdgeType, NodeKind
from code_intel.models import Node, is_property
from code_intel.review.checks import class_id_of
from code_intel.review.generated import header
from code_intel.review.whole import fence_for
from code_intel.skills.titles import Titles
from pipeline.frameworks.context import language_of_node
from pipeline.frameworks.tsast import ModuleInfo, module_info
from pipeline.languages.grammars import syntax_tree
from pipeline.ts_import_resolver import files_behind
from pipeline.ts_parser import language_of

if TYPE_CHECKING:
    from tree_sitter import Node as Syntax

    from code_intel.review.checks import Context, Index

_FOUR = frozenset({"python", "typescript", "go", "rust"})
_FUNCTIONS = CAN_BE_RUN - {NodeKind.CLASS}
_BODIES = frozenset(
    {
        "function_definition",
        "function_declaration",
        "generator_function_declaration",
        "method_definition",
        "method_declaration",
        "function_item",
        "arrow_function",
        "function_expression",
        "func_literal",
    }
)
_COMMENTS = frozenset({"comment", "line_comment", "block_comment"})
_STRINGS = frozenset({"string", "string_literal", "interpreted_string_literal", "raw_string_literal", "template_string"})
_NUMBERS = frozenset({"integer", "float", "number", "int_literal", "float_literal", "integer_literal"})
_MEMBERS = ("attribute", "property", "field")
_CALLS = frozenset({"call", "call_expression", "new_expression", "macro_invocation"})
_COMMON = frozenset(
    {"self", "this", "cls", "super", "Ok", "Err", "Some", "None", "nil", "null", "undefined", "true", "false", "True", "False"}
)
_DOUBLE = re.compile(r"^(fake|spy|stub|mock|noop|noOp|dummy)|(Fake|Spy|Stub|Mock)")
_VENDORED = re.compile(
    r"(^|/)(vendor|node_modules|third_party|_vendor|dist|build|generated|migrations|locales?|runtime-tests)(/|$)"
    r"|\.(min|gen|pb|generated)\.|_pb2|\.d\.ts$",
    re.IGNORECASE,
)
#: What only stands around the thing that is called: ``(run)(x)``, ``run!(x)``.
_AROUND = frozenset(
    {"parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression", "type_instantiation_expression"}
)
_WORD = re.compile(r"\w")
MAX_CANDIDATES = 5


class _PlaceData(TypedDict):
    path: str
    function: str
    start: int
    end: int
    first: int
    last: int
    code: str


class _CandidateData(TypedDict):
    kind: str
    changed: _PlaceData
    existing: _PlaceData
    calls: list[str]


@dataclass(frozen=True)
class Place:
    path: str
    function: str
    start: int
    end: int
    first: int
    last: int
    code: str

    def title(self) -> str:
        return f"{self.path}:{self.first}–{self.last} ({self.function})"

    def text(self) -> str:
        fence = fence_for(self.code)
        return f"{fence}text\n{self.code}\n{fence}"


@dataclass(frozen=True)
class Candidate:
    kind: str
    changed: Place
    existing: Place
    calls: tuple[str, ...] = ()

    @property
    def summary(self) -> str:
        what = "Both implementations have a similar body." if self.kind == "whole" else "Both implementations contain a matching block."
        return what + (f" The matching code calls {', '.join(self.calls)}." if self.calls else "")

    @property
    def suggestion(self) -> str:
        return "Consider sharing the implementation." if self.kind == "whole" else "Consider extracting the shared block."

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "changed": asdict(self.changed),
            "existing": asdict(self.existing),
            "calls": self.calls,
            "summary": self.summary,
            "suggestion": self.suggestion,
        }

    @classmethod
    def from_dict(cls, row: _CandidateData) -> Candidate:
        return cls(row["kind"], Place(**row["changed"]), Place(**row["existing"]), tuple(row["calls"]))


@dataclass(frozen=True)
class _Row:
    line: int
    syntax: tuple[str, ...]
    calls: frozenset[str]
    needles: tuple[bytes, ...]


@dataclass
class _Function:
    node: Node
    rows: list[_Row]
    calls: Counter[str]
    test_callback: bool = False

    @property
    def shape(self) -> list[tuple[str, ...]]:
        return [row.syntax for row in self.rows]


def _last(node: Syntax) -> Syntax | None:
    """The name that is called or read. None where none stands there: ``handlers[key](..)`` and ``(() => label)()`` do not say which function runs."""
    while node.named_children:
        inner = next((child for field in (*_MEMBERS, "name", "macro", "function") if (child := node.child_by_field_name(field))), None)
        if inner is None and node.type not in _AROUND:
            return None
        node = inner or node.named_children[0]
    return node


def _name(node: Syntax, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _qualified(node: Node) -> str:
    name = node.qualified_name or node.name
    if language_of_node(node) in {"python", "go"}:
        return name.partition(":")[2] or name
    return name.removeprefix(node.file_path + ":")


def _read(node: Node, body: Syntax, source: bytes) -> _Function:
    tokens: dict[int, list[str]] = defaultdict(list)
    calls: dict[int, list[str]] = defaultdict(list)
    needles: dict[int, list[bytes]] = defaultdict(list)
    kept: dict[int, str] = {}
    stack = [body]
    while stack:
        part = stack.pop()
        tag = part.type
        if tag in _COMMENTS or (
            tag == "expression_statement" and len(part.named_children) == 1 and part.named_children[0].type == "string"
        ):
            continue
        if tag in _CALLS:
            target = next((child for key in ("function", "constructor", "macro") if (child := part.child_by_field_name(key))), part)
            leaf = _last(target)
            name = _name(leaf, source) if leaf is not None else ""
            if leaf is not None and name and name not in _COMMON:
                kept[leaf.start_byte] = name
                calls[leaf.start_point.row + 1].append(name)
        elif tag in {"attribute", "member_expression", "selector_expression", "field_expression"}:
            if (leaf := _last(part)) is not None:
                kept.setdefault(leaf.start_byte, _name(leaf, source))
        if tag in _STRINGS or tag in _NUMBERS:
            tokens[part.start_point.row + 1].append("STR" if tag in _STRINGS else "NUM")
        elif not part.child_count:
            line = part.start_point.row + 1
            name = kept.get(part.start_byte)
            tokens[line].append(name or ("ID" if "identifier" in tag else tag))
            if name and name not in {"ID", "STR", "NUM"}:
                needles[line].append(name.encode("utf-8"))
            elif not part.is_named and (text := part.text) and b"\n" not in text and text == tag.encode("utf-8"):
                needles[line].append(text)
        else:
            stack.extend(reversed(part.children))
    rows = [
        _Row(line, tuple(row), frozenset(calls[line]), tuple(needles[line]))
        for line, row in sorted(tokens.items())
        if any(_WORD.search(word) for word in row)
    ]
    return _Function(node, rows, Counter(name for line in calls.values() for name in line))


def _eligible(index: Index, node: Node) -> bool:
    return (
        node.kind in _FUNCTIONS
        and node.start_line is not None
        and node.end_line is not None
        and not index.is_test(node)
        and not is_property(node.decorators)
        and not _VENDORED.search(node.file_path)
        and not any(_DOUBLE.search(name) for name in _qualified(node).split("."))
        and language_of_node(node) in _FOUR
    )


def _test_titles(index: Index, current: str, root: Syntax) -> Titles:
    def read(path: str) -> tuple[Syntax, ModuleInfo] | None:
        if path == current:
            parsed = root
        elif (tree := syntax_tree(path, index.snap.source(path), in_part=True)) is not None:
            parsed = tree.root_node
        else:
            return None
        return (parsed, module_info(parsed, language_of(PurePosixPath(path).suffix))) if not parsed.has_error else None

    def leads_to(path: str) -> dict[tuple[str, str], str]:
        file = index.nodes.get(f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}")
        return {(name, ""): target for name, target in files_behind((file.metadata or {}) if file else {}).items()}

    return Titles(index.snap.root, leads_to, read=read)


def _functions(index: Index, nodes: Sequence[Node], sources: Mapping[str, bytes] | None = None) -> list[_Function]:
    by_file: dict[str, list[Node]] = defaultdict(list)
    for node in nodes:
        if _eligible(index, node):
            by_file[node.file_path].append(node)
    out = []
    for path, file_nodes in by_file.items():
        source = sources[path] if sources is not None else index.snap.source(path)
        if not source or header(path, source.decode("utf-8", errors="replace")):
            continue
        tree = syntax_tree(path, source, in_part=True)
        if tree is None:
            continue
        titles: Titles | None = None
        starts = sorted({node.start_line for node in file_nodes if node.start_line is not None})
        by_span: dict[int, list[Syntax]] = defaultdict(list)
        stack = [tree.root_node]
        while stack:
            part = stack.pop()
            start = part.start_point.row + 1
            at = bisect_left(starts, start)
            if at == len(starts) or starts[at] > part.end_point.row + 1:
                continue
            stack.extend(reversed(part.named_children))
            if starts[at] != start:
                continue
            declaration = part.child_by_field_name("definition") if part.type == "decorated_definition" else part
            if declaration is not None and declaration.type in _BODIES and declaration.child_by_field_name("body") is not None:
                by_span[start].append(declaration)
        for node in file_nodes:
            assert node.start_line is not None and node.end_line is not None
            options = [part for part in by_span[node.start_line] if part.end_point.row + 1 <= node.end_line]
            if not options:
                continue
            declaration = max(options, key=lambda part: part.end_byte)
            body = declaration.child_by_field_name("body")
            assert body is not None
            found = _read(node, body, source)
            if found.rows:
                if language_of_node(node) == "typescript" and declaration.parent is not None and declaration.parent.type == "arguments":
                    if titles is None:
                        titles = _test_titles(index, path, tree.root_node)
                    found.test_callback = titles.is_test_callback(path, declaration)
                out.append(found)
    return out


def _fresh(item: _Function, prior: _Function | None) -> set[int]:
    if prior is None:
        return set(range(len(item.rows)))
    before = Counter(prior.shape)
    fresh = set()
    for i, row in enumerate(item.rows):
        if before[row.syntax]:
            before[row.syntax] -= 1
        else:
            fresh.add(i)
    return fresh


def _own(row: _Row, worth: Collection[tuple[str, ...]], defined: set[str]) -> int:
    if row.syntax not in worth or (row.calls and row.calls <= defined):
        return 0
    return len(row.syntax)


@dataclass
class _Suffix:
    length: int
    end: int
    back: int = -1
    forward: dict[tuple[str, ...], int] = field(default_factory=dict)


class _RowMatcher(difflib.SequenceMatcher):
    """Keep difflib's exact block boundaries, including its earliest-position ties."""

    def __init__(self, left: Sequence[tuple[str, ...]], right: Sequence[tuple[str, ...]]) -> None:
        self.left, self.right = left, right
        super().__init__(None, left, right, autojunk=False)

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None) -> difflib.Match:
        aa = len(self.left) if ahi is None else ahi
        bb = len(self.right) if bhi is None else bhi
        if (aa - alo) * (bb - blo) < 65_536:
            return super().find_longest_match(alo, aa, blo, bb)

        # Index the substrings of the right range in linear space. Each state keeps the
        # first end position, so the scan can choose the same tie as SequenceMatcher.
        suffixes = [_Suffix(0, blo - 1)]
        tail = 0
        for i in range(blo, bb):
            row = self.right[i]
            current = len(suffixes)
            suffixes.append(_Suffix(suffixes[tail].length + 1, i))
            p = tail
            while p >= 0 and row not in suffixes[p].forward:
                suffixes[p].forward[row] = current
                p = suffixes[p].back
            if p < 0:
                suffixes[current].back = 0
            else:
                q = suffixes[p].forward[row]
                if suffixes[q].length == suffixes[p].length + 1:
                    suffixes[current].back = q
                else:
                    clone = len(suffixes)
                    prior = suffixes[q]
                    suffixes.append(_Suffix(suffixes[p].length + 1, prior.end, prior.back, prior.forward.copy()))
                    while p >= 0 and suffixes[p].forward.get(row) == q:
                        suffixes[p].forward[row] = clone
                        p = suffixes[p].back
                    prior.back = suffixes[current].back = clone
            tail = current

        best = difflib.Match(alo, blo, 0)
        state = size = 0
        for i in range(alo, aa):
            row = self.left[i]
            while state and row not in suffixes[state].forward:
                state = suffixes[state].back
                size = suffixes[state].length
            if (next_state := suffixes[state].forward.get(row)) is None:
                continue
            state = next_state
            size += 1
            match = difflib.Match(i - size + 1, suffixes[state].end - size + 1, size)
            if size > best.size or (size == best.size and match[:2] < best[:2]):
                best = match
        return best


def _pair(
    new: _Function, old: _Function, fresh: Collection[int], worth: Collection[tuple[str, ...]], defined: set[str]
) -> tuple[str, tuple[int, int, int, int], int] | None:
    left, right = new.shape, old.shape
    groups = []
    for match in _RowMatcher(left, right).get_matching_blocks():
        if not match.size:
            continue
        end_a, end_b = match.a + match.size, match.b + match.size
        matched = list(range(match.a, end_a))
        if groups and match.a - groups[-1][2] <= 2 and match.b - groups[-1][3] <= 2:
            first_a, first_b, _, _, was = groups[-1]
            groups[-1] = first_a, first_b, end_a, end_b, was + matched
        else:
            groups.append((match.a, match.b, end_a, end_b, matched))
    if not groups:
        return None

    def useful(group: tuple[int, int, int, int, list[int]]) -> tuple[int, int]:
        weights = [weight for i in group[4] if i in fresh and (weight := _own(new.rows[i], worth, defined))]
        return sum(weights), len(weights)

    best = max(groups, key=lambda group: useful(group)[0])
    strength, lines = useful(best)
    own = sum(useful(group)[0] for group in groups)
    matched = sum(len(left[i]) for group in groups for i in group[4])
    left_size, right_size = sum(map(len, left)), sum(map(len, right))
    coverage = matched / max(left_size, right_size)
    apart = defined.intersection(new.calls - old.calls) and defined.intersection(old.calls - new.calls)
    if coverage >= 0.7 and own >= (15 if coverage >= 0.95 else 24) and not apart and min(left_size, right_size) >= 20:
        return "whole", (0, 0, len(left), len(right)), own
    if strength >= 36 and lines >= 4:
        return "block", best[:4], own
    return None


def _place(ctx: Context, fn: _Function, start: int, end: int) -> Place:
    node = fn.node
    assert node.start_line is not None and node.end_line is not None
    code = "\n".join(ctx.head.lines(node.file_path)[node.start_line - 1 : node.end_line])
    return Place(node.file_path, _qualified(node), node.start_line, node.end_line, fn.rows[start].line, fn.rows[end - 1].line, code)


def _same_interface(index: Index, left: Node, right: Node) -> bool:
    if left.name != right.name or left.kind != NodeKind.METHOD or right.kind != NodeKind.METHOD:
        return False
    left_targets = {edge.target_id for edge in index.outgoing.get(left.id, ()) if edge.type == EdgeType.IMPLEMENTS}
    if any(edge.type == EdgeType.IMPLEMENTS and edge.target_id in left_targets for edge in index.outgoing.get(right.id, ())):
        return True
    left_class, right_class = class_id_of(left), class_id_of(right)
    if left_class is None or right_class is None:
        return False
    left_bases = {left_class, *index.ancestors(left_class)}
    right_bases = {right_class, *index.ancestors(right_class)}
    return any(left.name in index.methods_of(base) for base in left_bases & right_bases)


def _inside(fn: _Function, outer: _Function) -> bool:
    a, b = fn.node, outer.node
    if a.file_path != b.file_path or a.id == b.id:
        return False
    assert a.start_line is not None and a.end_line is not None and b.start_line is not None and b.end_line is not None
    return b.start_line <= a.start_line and a.end_line <= b.end_line


def _line_requirement(tokens: tuple[bytes, ...]) -> tuple[tuple[bytes, ...], tuple[bytes, ...]] | None:
    if not tokens:
        return None
    anchors = sorted(set(tokens), key=lambda word: (word[:1].isalpha() or word.startswith(b"_"), len(word), word), reverse=True)
    return tuple(anchors[:3]), tokens


def _lines_with(source: bytes, anchor: bytes) -> list[tuple[int, int]]:
    lines = []
    start = 0
    while (at := source.find(anchor, start)) != -1:
        begin = max(start, source.rfind(b"\n", start, at) + 1)
        end = source.find(b"\n", at)
        if end == -1:
            end = len(source)
        cr = source.find(b"\r", begin, end)
        lines.append((begin, end if cr == -1 else cr))
        start = end + 1
    return lines


def _has_tokens(source: bytes, start: int, end: int, tokens: tuple[bytes, ...]) -> bool:
    for token in tokens:
        at = source.find(token, start, end)
        if at == -1:
            return False
        start = at + len(token)
    return True


def _plausible_lines(
    source: bytes,
    required: dict[tuple[str, ...], tuple[tuple[bytes, ...], tuple[bytes, ...]] | None],
) -> tuple[set[tuple[str, ...]], list[int] | None]:
    """Pick source lines with every required token in order, without normalizing them yet."""
    if None in required.values():
        # One unconstrained row requires the full file. Use that syntax pass
        # for all rows, without also scanning the raw file for their tokens.
        return set(required), None
    possible: set[tuple[str, ...]] = set()
    offsets: set[int] = set()
    by_anchor: dict[bytes, list[tuple[int, int]]] = {}
    frequency: dict[bytes, int] = {}
    for key, requirement in required.items():
        if requirement is None:
            continue
        anchors, tokens = requirement
        for word in anchors:
            if word not in frequency:
                frequency[word] = source.count(word)
        anchor = min(anchors, key=frequency.__getitem__)
        if not frequency[anchor]:
            continue
        if anchor not in by_anchor:
            by_anchor[anchor] = _lines_with(source, anchor)
        for start, end in by_anchor[anchor]:
            if _has_tokens(source, start, end, tokens):
                possible.add(key)
                offsets.add(start)
    lines = []
    start, number = 0, 1
    for offset in sorted(offsets):
        number += source.count(b"\n", start, offset)
        lines.append(number)
        start = offset
    return possible, lines


def _around_lines(nodes: list[Node], lines: list[int]) -> list[Node]:
    found = []
    for node in nodes:
        assert node.start_line is not None and node.end_line is not None
        at = bisect_left(lines, node.start_line)
        if at < len(lines) and lines[at] <= node.end_line:
            found.append(node)
    return found


def _search_files(
    index: Index,
    nodes: Sequence[Node],
    added: Sequence[_Function],
    fresh_by_id: dict[str, set[int]],
) -> tuple[list[_Function], set[str], set[tuple[str, ...]]]:
    by_file: dict[str, list[Node]] = defaultdict(list)
    for node in nodes:
        by_file[node.file_path].append(node)
    defined = {node.name for node in nodes}
    required: dict[tuple[str, ...], tuple[bytes, ...]] = {}
    for fn in added:
        for i in fresh_by_id.get(fn.node.id, ()):
            row = fn.rows[i]
            if len(row.syntax) >= 4 and not (row.calls and row.calls <= defined):
                common = required.get(row.syntax, row.needles)
                required[row.syntax] = common if common == row.needles else ()

    patterns = {key: _line_requirement(tokens) for key, tokens in required.items()}
    # Counting only actual function matches makes a frequent row permanently ineligible.
    # A raw source file can be skipped if it lacks a literal token required by each remaining row.
    often = max(4, len(nodes) * 0.004)
    count: Counter[tuple[str, ...]] = Counter()
    found = []
    for path, file_nodes in sorted(by_file.items()):
        if not patterns:
            break
        source = index.snap.source(path)
        contains, lines = _plausible_lines(source, patterns)
        if not contains:
            continue
        focus = file_nodes if lines is None else _around_lines(file_nodes, lines)
        for fn in _functions(index, focus, {path: source}):
            hits = contains.intersection(fn.shape)
            if hits:
                found.append(fn)
                count.update(hits)
                for key in hits:
                    if count[key] > often:
                        patterns.pop(key, None)
    return found, defined, set(patterns)


def candidates(ctx: Context) -> list[Candidate]:
    """Rank proposed repeats on the head graph and quote only evidence from its snapshot."""
    changed = (ctx.added_ids | ctx.modified_ids) - set(ctx.moved.values()) - set(ctx.renamed.values())
    moved_files = {fd.new_path for fd in ctx.diff.files if fd.status == "renamed"}
    changed = {
        sid
        for sid in changed
        if sid in ctx.hix.symbols and ctx.hix.symbols[sid].file_path not in moved_files and _eligible(ctx.hix, ctx.hix.symbols[sid])
    }
    if not changed:
        return []
    prior = {fn.node.id: fn for fn in _functions(ctx.bix, [ctx.bix.symbols[sid] for sid in changed if sid in ctx.bix.symbols])}
    pending = _functions(ctx.hix, [ctx.hix.symbols[sid] for sid in changed])
    fresh_by_id = {
        fn.node.id: fresh
        for fn in pending
        if len(fn.rows) >= 3
        and sum(len(row.syntax) for row in fn.rows) >= 20
        and len(fresh := _fresh(fn, prior.get(fn.node.id))) >= (4 if fn.node.id in prior else 3)
    }
    if not fresh_by_id:
        return []
    languages = {language_of_node(ctx.hix.symbols[sid]) for sid in fresh_by_id}
    ranked = []
    for language in languages:
        nodes = [node for node in ctx.hix.symbols.values() if language_of_node(node) == language and _eligible(ctx.hix, node)]
        added = [fn for fn in pending if language_of_node(fn.node) == language]
        inventory, defined, worth = _search_files(ctx.hix, nodes, added, fresh_by_id)
        ranked.extend(_ranked(ctx.hix, inventory, fresh_by_id, defined, worth))
    ranked.sort(key=lambda row: (not row[0], -row[1], row[2].node.id, row[3].node.id))
    suggestions = []
    seen: set[frozenset[str]] = set()
    for whole, _, new, old, (a, b, a_end, b_end) in ranked:
        ids = frozenset((new.node.id, old.node.id))
        if ids in seen or any(_inside(new, wider) and _inside(old, counterpart) for _, _, wider, counterpart, _ in ranked):
            continue
        seen.add(ids)
        calls = set().union(*(row.calls for row in new.rows[a:a_end])) & set().union(*(row.calls for row in old.rows[b:b_end]))
        suggestions.append(
            Candidate("whole" if whole else "block", _place(ctx, new, a, a_end), _place(ctx, old, b, b_end), tuple(sorted(calls)))
        )
        if len(suggestions) == MAX_CANDIDATES:
            break
    return suggestions


def _ranked(
    index: Index,
    inventory: list[_Function],
    fresh_by_id: dict[str, set[int]],
    defined: set[str],
    worth: set[tuple[str, ...]],
) -> list[tuple[bool, int, _Function, _Function, tuple[int, int, int, int]]]:
    inventory.sort(key=lambda fn: (fn.node.file_path, fn.node.start_line or 0, fn.node.id))
    by_row: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for i, fn in enumerate(inventory):
        for row in worth.intersection(fn.shape):
            by_row[row].append(i)
    ranked = []
    for new in inventory:
        if not (fresh := fresh_by_id.get(new.node.id)):
            continue
        near: Counter[int] = Counter()
        for i, row in enumerate(new.rows):
            if i in fresh and (weight := _own(row, worth, defined)):
                for match in by_row.get(row.syntax, ()):
                    if not (new.test_callback and inventory[match].test_callback):
                        near[match] += weight
        best = None
        for i, weight in near.most_common(25):
            old = inventory[i]
            if weight < 16 or old is new:
                continue
            if (
                old.node.file_path == new.node.file_path
                and (old.node.start_line or 0) <= (new.node.end_line or 0)
                and (new.node.start_line or 0) <= (old.node.end_line or 0)
            ):
                continue
            if (
                _qualified(old.node) == _qualified(new.node)
                and PurePosixPath(old.node.file_path).parent == PurePosixPath(new.node.file_path).parent
            ):
                continue
            if _same_interface(index, new.node, old.node):
                continue
            if result := _pair(new, old, fresh, worth, defined):
                kind, (a, b, a_end, b_end), strength = result
                order = kind == "whole", strength
                if best is None or order > best[0]:
                    best = order, old, (a, b, a_end, b_end)
        if best is not None:
            (whole, strength), old, (a, b, a_end, b_end) = best
            ranked.append((whole, strength, new, old, (a, b, a_end, b_end)))
    return ranked
