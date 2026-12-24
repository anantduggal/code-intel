"""The oracle grades a real deletion, even when the detector missed the declaration."""

import sys
import tempfile
from pathlib import Path

import pytest

from eval.dead.polyglot.declarations import Claim, locate, mentions
from eval.dead.polyglot.deletion import Checks, grade

pytestmark = pytest.mark.measuring


@pytest.mark.parametrize(
    ("file", "source", "line", "name", "expected"),
    [
        ("ui.tsx", "/* π */ export const Cart = () => <div/>;\nconst value = 1", 1, "Cart", "/* π */ \nconst value = 1"),
        ("shop.ts", "@Injectable()\nexport class Shop {}\nexport const other = 2", 1, "Shop", "\nexport const other = 2"),
        ("shop.ts", "class Shop { @Get()\norder() {} }", 2, "order", "class Shop {  }"),
        ("cart.go", "package shop\ntype Cart struct{}\n", 2, "Cart", "package shop\n\n"),
        ("cart.go", "type (\nCart = View\nCost int\n)", 2, "Cart", "type (\n\nCost int\n)"),
        ("cart.go", "package shop\nfunc (c Cart) add() {}\nfunc keep() {}", 2, "add", "package shop\n\nfunc keep() {}"),
        ("Shop.java", "class Shop { void add() {}\nprivate void add(int n) {} }", 2, "add", "class Shop { void add() {}\n }"),
    ],
)
def test_deletes_only_the_named_declaration(file: str, source: str, line: int, name: str, expected: str) -> None:
    data = source.encode()
    symbol = locate(Claim(file, line, name), data)
    assert symbol is not None
    assert (data[: symbol.start] + data[symbol.end :]).decode() == expected


def test_ambiguous_or_partial_deletions_are_unmapped() -> None:
    assert locate(Claim("value.ts", 1, "a"), b"export const a=1, b=2;") is None
    assert locate(Claim("Shop.java", 1, "add"), b"class Shop { void add() {} void add(int n) {} }") is None


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        (".go", "package shop\nvar key = `Cart`"),
        (".ts", "const key = 'Cart'"),
        (".java", 'class Shop { String key = "Cart"; }'),
        (".yaml", "handler: Cart"),
    ],
)
def test_possible_reflection_is_evidence(tmp_path: Path, suffix: str, source: str) -> None:
    path = tmp_path / ("source" + suffix)
    path.write_text(source)
    assert mentions(path, "Cart")
    assert not mentions(path, "Car")


def _checks(*, library: bool = False) -> Checks:
    # A compiler and a test stand-in with distinct failure modes. A reused workspace fails on the marker.
    compile_step = "from pathlib import Path; Path('marker').touch(exist_ok=False); assert 'required' in Path('src.ts').read_text()"
    compile_step += "\nif Path('src.ts').read_text().endswith('\\n}\\n'): raise SystemExit('src.ts: unexpected brace')"
    test_step = "from pathlib import Path; assert 'covered' in Path('src.ts').read_text()"
    return Checks(((sys.executable, "-c", compile_step),), (sys.executable, "-c", test_step), library=library)


def test_verdicts_depend_on_clean_build_tests_and_string_references(tmp_path: Path) -> None:
    path = tmp_path / "src.ts"
    names = ["required", "covered", "spare", "registered"]
    source = "".join(f"export function {name}() {{}}\n" for name in names)
    path.write_text(source)
    (tmp_path / "config.yaml").write_text("handler: registered")
    claims = [Claim("src.ts", line, name) for line, name in enumerate(names, 1)]
    result = list(grade(tmp_path, claims, _checks()))
    assert [row.label for row in result] == ["alive", "alive", "dead", "unsure"]
    assert path.read_text() == source
    assert not (tmp_path / "marker").exists()
    assert next(grade(tmp_path, [claims[2]], _checks(library=True))).label == "unused_export"


def test_a_workspace_behind_a_symlinked_temp_folder_still_holds_its_own_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # macOS's temporary folder (/var/folders/...) is a symlink into /private/var: every claim there used to look
    # external ("missing or external source"). A symlinked temp folder reproduces that on every system.
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(link))
    repo = tmp_path / "repo"
    repo.mkdir()
    names = ["required", "covered", "spare"]
    (repo / "src.ts").write_text("".join(f"export function {name}() {{}}\n" for name in names))
    claims = [Claim("src.ts", line, name) for line, name in enumerate(names, 1)]
    assert [row.label for row in grade(repo, claims, _checks())] == ["alive", "alive", "dead"]


def test_failure_before_any_deletion_invalidates_the_experiment(tmp_path: Path) -> None:
    (tmp_path / "src.ts").write_text("function spare() {}")
    with pytest.raises(RuntimeError, match="Baseline failed"):
        list(grade(tmp_path, [Claim("src.ts", 1, "spare")], _checks()))


def test_external_symlink_cannot_be_edited(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = tmp_path / "outer.ts"
    target.write_text("function spare() {}")
    (root / "src.ts").symlink_to(target)
    with pytest.raises(ValueError, match="External symlink"):
        list(grade(root, [Claim("src.ts", 1, "spare")], _checks()))
    assert target.read_text() == "function spare() {}"


def test_cli_uses_relative_positions_and_runs_all_checks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json
    import shlex

    from eval.dead.polyglot.__main__ import main

    (tmp_path / "src.ts").write_text("const required=1; const covered=1;\nfunction spare() {}")
    checks = _checks()
    main(["--repo", str(tmp_path), "--compile", shlex.join(checks.compile[0]), "--tests", shlex.join(checks.tests), "src.ts:2:spare"])
    assert json.loads(capsys.readouterr().out)["label"] == "dead"


def test_cli_rejects_out_of_tree_claims() -> None:
    from eval.dead.polyglot.__main__ import main

    with pytest.raises(SystemExit) as error:
        main(["--repo", ".", "--compile", "compile", "--tests", "test", "../outer.ts:1:spare"])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("source", "name", "expected"),
    [
        ("export default cart.total;\nuse(cart)", "default", "\nuse(cart)"),
        ("export type Money = number;", "Money", ""),
        ("export interface Cart {}", "Cart", ""),
        ("export const { a, b, c } = cart", "a", "export const { b, c } = cart"),
        ("export const { a, b, c } = cart", "b", "export const { a, c } = cart"),
        ("export const { a, b, c } = cart", "c", "export const { a, b } = cart"),
    ],
)
def test_typescript_export_reports_preserve_siblings(source: str, name: str, expected: str) -> None:
    data = source.encode()
    symbol = locate(Claim("entry.ts", 1, name), data)
    assert symbol and symbol.public
    assert (data[: symbol.start] + data[symbol.end :]).decode() == expected


def test_dependent_bindings_cannot_be_removed_independently() -> None:
    for pattern in ("{ a, ...rest }", "{ a, b = a }", "[a, b]"):
        assert locate(Claim("entry.ts", 1, "a"), f"export const {pattern} = cart".encode()) is None


@pytest.mark.parametrize(
    ("file", "source", "line"),
    [
        ("command_win.go", "//go:build windows\n\npackage shop\nfunc spare() {}\n", 4),
        ("excluded.ts", "export function spare() {}\n", 1),
        ("Other.java", "class Other { void spare() {} }\n", 1),
    ],
)
def test_passing_checks_on_an_ignored_source_do_not_confirm_deletion(tmp_path: Path, file: str, source: str, line: int) -> None:
    (tmp_path / "src.ts").write_text("const required=1; const covered=1;")
    (tmp_path / file).write_text(source)
    result = next(grade(tmp_path, [Claim(file, line, "spare")], _checks(library=True)))
    assert result.label == "unsure"
    assert "coverage" in result.reason
    assert (tmp_path / file).read_text() == source


def test_unrelated_compiler_failure_does_not_establish_coverage(tmp_path: Path) -> None:
    (tmp_path / "src.ts").write_text("function spare() {}")
    compiler = "from pathlib import Path\nif Path('src.ts').read_text().endswith('\\n'): raise SystemExit('other/src.ts: failed')"
    checks = Checks(((sys.executable, "-c", compiler),), (sys.executable, "-c", "pass"))
    result = next(grade(tmp_path, [Claim("src.ts", 1, "spare")], checks))
    assert result.label == "unsure"
    assert "coverage" in result.reason
