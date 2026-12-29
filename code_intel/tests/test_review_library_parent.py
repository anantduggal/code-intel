"""Declaration checks must distinguish missing members from unread package parents."""

from pathlib import Path

import pytest

from code_intel.review.engine import review
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git


@pytest.mark.parametrize(
    ("parent", "expected"),
    [
        ("total(x: number): number;", False),
        ("other(): number;", True),
        ("static total(x: number): number;", True),
        ("private total(x: number): number;", True),
        ("total(x: string): string;", True),
        (None, False),
    ],
)
def test_override_of_a_library_parent(tmp_path: Path, parent: str | None, expected: bool) -> None:
    order = 'import { Far as Base } from "far";\nexport class Order extends Base { total(x: any): any { return x; } }\n'
    paid = 'import { Order } from "./order";\nexport class Paid extends Order {\n  override total(x: number): number { return x; }\n}\n'
    root = write_repo(
        tmp_path / "repo",
        {".gitignore": "node_modules/\n", "package.json": '{"dependencies":{"far":"1.0.0"}}', "order.ts": order, "paid.ts": paid},
    )
    git(root, "commit", "-qm", "base")
    if parent is not None:
        library = root / "node_modules/far"
        library.mkdir(parents=True)
        (library / "package.json").write_text('{"name":"far","types":"entry.d.ts","version":"1.0.0"}')
        (library / "entry.d.ts").write_text('export { Root as Far } from "./types";\n')
        (library / "types.d.ts").write_text(f"declare class Parent {{ {parent} }}\nexport declare class Root extends Parent {{}}\n")
    (root / "order.ts").write_text(order.replace("total(x: any): any { return x; }", ""))
    git(root, "commit", "-qam", "remove method")
    errors = [s for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" for s in f.places if s.path == "paid.ts"]
    assert [s.line for s in errors] == ([3] if expected else [])
    if parent and "string" in parent:
        assert "incompatible" in errors[0].note


@pytest.mark.parametrize("member", ["sum(): number;", "other(): number;", "abstract sum(): number;", None])
def test_interface_member_from_library(tmp_path: Path, member: str | None) -> None:
    order = "export interface Order { total(): number; }\n"
    paid = 'import { Order } from "./order";\nimport { Far } from "far";\nexport class Paid extends Far implements Order { total() { return 2; } }\n'
    root = write_repo(
        tmp_path / "repo",
        {".gitignore": "node_modules/\n", "package.json": '{"dependencies":{"far":"1.0.0"}}', "order.ts": order, "paid.ts": paid},
    )
    git(root, "commit", "-qm", "base")
    library = root / "node_modules/far"
    library.mkdir(parents=True)
    if member is not None:
        (library / "package.json").write_text('{"name":"far","version":"1.0.0"}')
        (library / "index.d.ts").write_text(f"export declare abstract class Far {{ {member} }}\n")
    (root / "order.ts").write_text(order.replace("total", "sum"))
    git(root, "commit", "-qam", "rename requirement")
    errors = [f for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error"]
    assert bool(errors) == (member is not None and member != "sum(): number;")
    assert all("`sum`" in f.title for f in errors)


@pytest.mark.parametrize("head_version", ["1.0.0", "2.0.0", "^1.0.0", "loose"])
def test_review_does_not_use_a_different_installed_version(tmp_path: Path, head_version: str) -> None:
    order = 'import { Far } from "far";\nexport class Order extends Far { total() { return 1; } }\n'
    paid = 'import { Order } from "./order";\nexport class Paid extends Order { override total() { return 2; } }\n'
    package = '{"dependencies":{"far":"1.0.0"}}'
    root = write_repo(tmp_path / "repo", {".gitignore": "node_modules/\n", "package.json": package, "order.ts": order, "paid.ts": paid})
    git(root, "commit", "-qm", "base")
    lib = root / "node_modules/far"
    lib.mkdir(parents=True)
    (lib / "package.json").write_text('{"name":"far","version":"1.0.0","exports":{".":{"types":"./far.d.ts"}}}')
    (lib / "far.d.ts").write_text("export declare class Far { other(): number; }\n")
    (root / "order.ts").write_text(order.replace("total() { return 1; }", ""))
    if head_version == "loose":
        (lib / "package.json").unlink()
        (lib / "far.d.ts").rename(lib / "index.d.ts")
    else:
        (root / "package.json").write_text(package.replace("1.0.0", head_version))
    git(root, "commit", "-qam", "remove total")
    errors = [s for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" for s in f.places if s.path == "paid.ts"]
    assert bool(errors) == (head_version == "1.0.0")


@pytest.mark.parametrize("local", [False, True])
def test_override_inherits_a_new_signature(tmp_path: Path, local: bool) -> None:
    parent = "export class Far { total(x: string): string { return x; } }\n"
    order = 'import { Far } from "parent";\nexport class Order extends Far { total(x: any): any { return x; } }\n'
    paid = 'import { Order } from "./order";\nexport class Paid extends Order { override total(x: number): number { return x; } }\n'
    files = {
        "order.ts": order,
        "paid.ts": paid,
        "parent.ts" if local else "parent.d.ts": parent if local else "export declare class Far { total(x: string): string; }\n",
        "tsconfig.json": '{"compilerOptions":{"paths":{"parent":["./parent"]}}}',
    }
    root = write_repo(tmp_path / "repo", files)
    git(root, "commit", "-qm", "base")
    (root / "order.ts").write_text(order.replace("total(x: any): any { return x; }", ""))
    git(root, "commit", "-qam", "remove permissive overload")
    errors = [s for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" for s in f.places if s.path == "paid.ts"]
    assert len(errors) == 1 and "incompatible" in errors[0].note


@pytest.mark.parametrize(
    ("params", "broken"),
    [
        ("...args: string[]", False),
        ("...args: [...items: string[]]", False),
        ("...args: [...string[]]", False),
        ("...args: number[]", False),
        ("this: Paid", False),
        ("value?: string", False),
        ("...args: [string?]", False),
        ("...args: [string]", True),
        ("value: string", True),
        ("value = 'a'", False),
        ("...args: [first: string, ...more: string[]]", True),
        ("...args: [first?: string]", False),
        ("value: void", False),
        ("value: void | string", False),
        ("value: Empty", False),
        ("value: undefined", True),
        ("value: number", True),
        ("a: void, b: void", False),
        ("a: void, b: number", True),
        ("a: number, b: void", True),
        ("a = 1, b: void", True),
        ("...args: [void]", False),
        ("...args: [v: void]", False),
        ("...args: [value: number, tail: void]", True),
        ("...args: [...number[], void]", False),
        ("...args: [...head: number[], last: void]", False),
        ("...args: [...number[], number]", False),
        ("...args: [number, ...number[], number]", True),
        ("...args: [value: void, ...rest: number[], tail: number]", False),
    ],
)
def test_override_minimum_arguments(tmp_path: Path, params: str, broken: bool) -> None:
    method = "total(...args: any[]): number { return 1; }"
    order = 'import { Far } from "./parent";\nexport class Order extends Far { ' + method + " }\n"
    paid = 'import { Order } from "./order";\nexport class Paid extends Order { override total(' + params + "): number { return 2; } }\n"
    paid += "type Empty = void;\n"
    files = {"parent.ts": "export class Far { total(): number { return 0; } }\n", "order.ts": order, "paid.ts": paid}
    root = write_repo(tmp_path / "repo", files)
    git(root, "commit", "-qm", "before")
    (root / "order.ts").write_text(order.replace(method, ""))
    git(root, "commit", "-qam", "inherit zero argument method")
    errors = [s for f in review(root, "HEAD~1..HEAD").findings if f.severity == "error" for s in f.places if s.path == "paid.ts"]
    assert bool(errors) == broken
