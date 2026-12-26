"""Writes ``pipeline/languages/rust_std_methods.txt``: the methods that std's types have themselves, from the documentation that comes with a toolchain.

The compiler wrote that documentation, so the methods that a macro makes (`u8::pow`) are in it. A type without methods has its line, too. Behind ` = `
stand those traits that the type has whatever its arguments are, of the traits that an `impl` below asks for: `Cell<T>::get` is there where T is `Copy`.
`std::sync::atomic::AtomicU64 is Atomic<u64>` is another name of a type. An indented line is an `impl` as it is written there, and behind it its methods, each with how it takes `self` (`.` not at all, `=` by value, `&`, `&mut`, or the type that is written) and the version that has
it. What is unstable is left out: rustc passes over it in a program for stable Rust.

    python3 tools/rust_std_methods.py            writes the list from the installed toolchain
    python3 tools/rust_std_methods.py --check    says where the installed toolchain has another one
"""

from __future__ import annotations

import html
import re
import subprocess
import sys
from pathlib import Path

LIST = Path(__file__).parents[1] / "pipeline" / "languages" / "rust_std_methods.txt"
_PAGE = re.compile(r"(?:struct|enum|union|primitive|type)\.(\w+)\.html")
_ALIAS = re.compile(r'<pre class="rust item-decl"><code>(pub type .*?);</code>', re.DOTALL)
_IMPL = re.compile(r'<section id="impl-[^"]*" class="impl">.*?<h3 class="code-header">(.*?)</h3>', re.DOTALL)
_METHOD = re.compile(
    r'<section id="method\.[^"]*" class="method">(.*?)<h4 class="code-header">(.*?)</h4></section>(<span class="item-info">.*?</summary>)?',
    re.DOTALL,
)
_SINCE = re.compile(r'class="since"[^>]*>([\d.]+)')
_SELF = re.compile(r"\s*(?:mut\s+)?(&(?:'\w+\s+)?(?:mut\s+)?)?(?:mut\s+)?self\b(?:\s*:\s*(.*))?", re.DOTALL)
#: What the page of a primitive type is called -> how Rust writes the type.
_PRIMITIVES = {"slice": "[]", "array": "[;]", "pointer": "*", "reference": "&", "tuple": "()", "unit": "()", "fn": "fn", "never": "!"}


#: What the allocator of a type has to be. Stable Rust names none, so it is always the one of std, which is all of this.
_ALLOCATOR = re.compile(r"\b\w+: Allocator(?:Clone)?(?: \+ (?:Clone|'static))*")
_UNSTABLE = re.compile(r'class="item-info"><div class="stab unstable"')
#: How the head of an impl for such a type begins: the page of a slice shows what `Box<[T]>` has, too.
_HEADS = {
    "slice": r"\[[^;]*\]$",
    "array": r"\[.*;",
    "pointer": r"\*",
    "reference": "&",
    "tuple": r"\(",
    "unit": r"\(",
    "fn": "fn",
    "never": "!",
}


def _type_of(head: str) -> str:
    """`Vec<T, A>` of `impl<T, A> Vec<T, A>where A: Allocator`."""
    rest, depth = head.removeprefix("impl").strip(), 0
    if rest.startswith("<"):
        for at, letter in enumerate(rest):
            depth += (letter == "<") - (letter == ">" and rest[at - 1] != "-")
            if depth == 0:
                rest = rest[at + 1 :].strip()
                break
    return rest.split("where", 1)[0].strip()


def _text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", markup)).split())


def _first_argument(signature: str) -> str:
    """What stands before the first comma between the parentheses of a function."""
    depth = 0
    start = re.search(r"\bfn \w+", signature)
    assert start is not None, signature
    begin = None
    for at in range(start.end(), len(signature)):
        letter = signature[at]
        if letter == ">" and signature[at - 1] == "-":
            continue
        if letter in "(<[":
            depth += 1
            if letter == "(" and depth == 1 and begin is None:
                begin = at + 1
        elif letter in ")>]":
            depth -= 1
            if depth == 0 and begin is not None and letter == ")":
                return signature[begin:at]
        elif letter == "," and depth == 1 and begin is not None:
            return signature[begin:at]
    raise ValueError(signature)


def _takes(signature: str) -> str:
    found = _SELF.fullmatch(_first_argument(signature))
    if found is None:
        return "."
    if found[2]:
        return found[2].replace(" ", "")
    return "=" if found[1] is None else "&mut" if "mut" in found[1] else "&"


def methods_of(page: str, default_since: str) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """Each `impl` of a type's page with its stable methods: name, how it takes `self`, since when."""
    begin = page.find('id="implementations-list"')
    if begin < 0:
        return []
    ends = [
        at
        for mark in ('id="deref-methods', 'id="trait-implementations"', 'id="synthetic-implementations"')
        if (at := page.find(mark, begin)) > 0
    ]
    part = page[begin : min(ends, default=len(page))]
    heads = list(_IMPL.finditer(part))
    found = []
    for head, after in zip(heads, [*heads[1:], None], strict=True):
        methods = []
        for method in _METHOD.finditer(part, head.end(), after.start() if after is not None else len(part)):
            if 'class="stab unstable"' in (method[3] or ""):
                continue
            since, signature = _SINCE.search(method[1]), _text(method[2])
            name = re.search(r"\bfn (\w+)", signature)
            assert name is not None, signature
            methods.append((name[1], _takes(signature), since[1] if since is not None else default_since))
        if methods:
            found.append((_text(head[1]), methods))
    return found


def _bounds(head: str) -> set[str]:
    """The traits that the head of an `impl` asks for."""
    return set(re.findall(r"[:+] *(?:\w+::)*([A-Z]\w*)", re.sub(r"\b\w+::(?=\w)|::", "", head)))


def _traits_of(page: str, type_name: str) -> list[str]:
    """The traits that a type has whatever its arguments are."""
    begin = page.find('id="trait-implementations-list"')
    ends = [at for mark in ('id="synthetic-implementations"', 'id="blanket-implementations"') if (at := page.find(mark, begin)) > 0]
    found = set()
    for head in map(_text, re.findall(r'<h3 class="code-header">(impl.*?)</h3>', page[begin : min(ends, default=len(page))], re.DOTALL)):
        of = re.fullmatch(r"impl(?:<(.*?)>)? (\w+) for (?:\w+::)*(\w+)(?:<(.*?)>)?(?:where (.*))?", head)
        if of is None or of[3] != type_name:
            continue
        conditions = _ALLOCATOR.sub("", f"{of[1] or ''}, {of[5] or ''}")
        own = {part.split(":")[0].strip() for part in (of[1] or "").split(",")}
        if not _bounds(conditions) and {part.strip() for part in (of[4] or "").split(",")} <= own | {""}:
            found.add(of[2])
    return sorted(found)


def _another_name(page: str, name: str) -> str | None:
    """`Atomic<u64>` of the page of `AtomicU64`."""
    alias = _ALIAS.search(page)
    of = re.fullmatch(rf"pub type {name} = (\w+(?:<\w+>)?)", _text(alias[1])) if alias is not None else None
    return of[1] if of is not None else None


def written(docs: Path) -> str:
    lines, asked = list[tuple[str, list[str]]](), set[str]()
    pages = [(path, page[1]) for path in sorted((docs / "std").rglob("*.html")) if (page := _PAGE.fullmatch(path.name)) is not None]
    aliases = dict[Path, str]()
    for path, of_name in pages:
        # what a `c_char` is hangs on the target, so nothing of `std::ffi` and `std::os`
        if path.name.startswith("type.") and path.relative_to(docs).parts[1] not in ("os", "ffi"):
            text = path.read_text()
            if not _UNSTABLE.search(text[: text.find('id="aliased-type"')]) and (other := _another_name(text, of_name)) is not None:
                aliases[path] = other
    # `Atomic` is not stable by that name, and its methods are, by the name `AtomicU64`
    shown = {(path.parent, other.split("<")[0]) for path, other in aliases.items()}
    for path, of_name in pages:
        where = path.parent.relative_to(docs).parts
        name = _PRIMITIVES.get(of_name, of_name) if path.name.startswith("primitive.") else "::".join((*where, of_name))
        if path.name.startswith("type."):
            if path in aliases:
                lines.append((f"{name} is {aliases[path]}", []))
            continue
        text = path.read_text()
        top = text[:at] if (at := text.find('id="implementations"')) > 0 else text[: text.find('id="trait-implementations"')]
        is_unstable = _UNSTABLE.search(top[:at] if (at := top.find('class="docblock"')) > 0 else top) is not None
        if 'http-equiv="refresh"' in text[:2000] or (is_unstable and (path.parent, of_name) not in shown):
            continue
        since = _SINCE.search(top)
        of = _HEADS.get(of_name, rf"(?:\w+::)*{of_name}\b")
        impls = [
            (head, methods)
            for head, methods in methods_of(text, since[1] if since is not None else "1.0.0")
            if re.match(of, _type_of(head))
        ]
        lines.append((name, _traits_of(text, of_name)))
        for head, methods in impls:
            asked |= _bounds(head)
            lines.append((f"  {head}", []))
            lines.append(("    " + " ".join(f"{name}|{takes}|{version.removesuffix('.0')}" for name, takes, version in methods), []))
    return (
        "\n".join(
            line + (f" = {' '.join(has)}" if (has := [trait for trait in traits if trait in asked]) else "") for line, traits in lines
        )
        + "\n"
    )


def main() -> int:
    root = subprocess.run(["rustc", "--print", "sysroot"], check=True, capture_output=True, text=True).stdout.strip()
    version = subprocess.run(["rustc", "--version"], check=True, capture_output=True, text=True).stdout.split()[1]
    docs = Path(root) / "share" / "doc" / "rust" / "html"
    if not (docs / "std").is_dir():
        print(f"no documentation in {root}: rustup component add rust-docs")
        return 2
    text = f"# rustc {version}; written by tools/rust_std_methods.py\n" + written(docs)
    if "--check" in sys.argv:
        same = LIST.read_text() == text
        print("the same" if same else f"rustc {version} has other methods: python3 tools/rust_std_methods.py")
        return 0 if same else 1
    LIST.write_text(text)
    print(f"{LIST}: {len(text):,} bytes, {text.count('|') // 2:,} methods")
    return 0


if __name__ == "__main__":
    sys.exit(main())
