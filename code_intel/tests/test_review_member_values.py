"""Member replacements keep a name and distinguish callers from readers."""

import json

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.review.engine import review


def test_review_names_calls_and_keeps_property_readers_for_review(git_repo):
    repo = git_repo("members")
    repo.write(
        "shop.py",
        """class Cart:
    @property
    def label(self):
        return 'shop'

    def amount(self):
        return 1

    def discarded(self):
        return 2

def use(cart: Cart):
    label = cart.label
    upper = cart.label.upper()
    reference = cart.amount
    first = cart.amount()
    second = cart.amount()
    missing = cart.discarded()
    return label, upper, reference, first, second, missing
""",
    )
    repo.commit("methods and property")
    path = repo.path / "shop.py"
    path.write_text(
        path.read_text().replace(
            "    @property\n    def label(self):\n        return 'shop'\n\n"
            "    def amount(self):\n        return 1\n\n"
            "    def discarded(self):\n        return 2\n",
            "    label = 1\n    amount = 1\n",
        )
    )
    repo.commit("replace members with values")
    report = review(repo.path, "HEAD~1..HEAD")
    findings = [f for f in report.findings if f.rule == "member-became-value"]
    prop = [f for f in findings if f.symbol and ":Cart.label:" in f.symbol]
    calls = [f for f in findings if ":Cart.amount:" in f.facts.get("member", "")]
    assert len(prop) == 1 and prop[0].severity == "warning"
    assert {(e.path, e.line) for e in prop[0].evidence} == {("shop.py", 6), ("shop.py", 7)}
    assert {(f.path, f.line, f.severity) for f in calls} == {
        ("shop.py", 9, "error"),
        ("shop.py", 10, "error"),
    }
    assert all("use" in f.message for f in calls)
    removed = [f for f in report.findings if f.rule == "removed-still-referenced"]
    assert removed and all(f.symbol and ":Cart.discarded:" in f.symbol for f in removed)


def test_review_asks_to_check_wrapped_methods_without_claiming_a_call_fails(git_repo):
    repo = git_repo("wrapped")
    repo.write(
        "shop.py",
        """from functools import partialmethod

class Cart:
    def amount(self):
        return 1

    def wrapped(self):
        return 2

def read(cart: Cart):
    return cart.amount(), cart.wrapped()
""",
    )
    repo.commit("methods")
    path = repo.path / "shop.py"
    path.write_text(
        path.read_text()
        .replace(
            "    def amount(self):\n        return 1\n\n    def wrapped(self):\n        return 2\n",
            "    amount = partialmethod(int, 1)\n    wrapped = once(lambda self: 2)\n",
        )
        .replace("class Cart:", "def once(f):\n    return f\n\nclass Cart:")
    )
    repo.commit("callable objects")
    findings = review(repo.path, "HEAD~1..HEAD").findings
    members = [f for f in findings if f.rule == "member-became-value"]
    assert len(members) == 2 and all(f.severity == "warning" and f.line in (7, 8) for f in members)
    assert all([(site.path, site.line) for site in f.evidence] == [("shop.py", 11)] for f in members)
    assert not any(f.rule == "removed-still-referenced" for f in findings)


def test_fail_on_error_distinguishes_a_literal_from_a_field_that_can_be_reassigned(git_repo):
    repo = git_repo("field")
    repo.write(
        "shop.py", "class Cart(object):\n    def amount(self):\n        return 1\n\ndef read(cart: Cart):\n    return cart.amount()\n"
    )
    base = repo.commit("method")
    invoke = CliRunner().invoke
    for init, severity, exit_code in (("", "error", 1), ("\n    def __init__(self):\n        self.amount = lambda: 1\n", "warning", 0)):
        repo.write("shop.py", "class Cart(object):\n    amount = False\n" + init + "\ndef read(cart: Cart):\n    return cart.amount()\n")
        head = repo.commit(severity)
        result = invoke(
            cli, ["review", f"{base}..{head}", "--no-model", "--repo", str(repo.path), "--format", "json", "--fail-on", "error"]
        )
        assert result.exit_code == exit_code, result.output
        issues = [f for f in json.loads(result.output)["findings"] if f["rule"] == "member-became-value"]
        assert [f["severity"] for f in issues] == [severity]


@pytest.mark.parametrize("extends", [False, True])
def test_typescript_reports_a_literal_call_and_lists_getter_readers(git_repo, extends):
    repo = git_repo("typescript")
    repo.write("package.json", '{"name":"shop"}')
    header = "class Base {}\nexport class Cart extends Base {\n" if extends else "export class Cart {\n"
    repo.write("cart.ts", header + "  get label() { return 'x'; }\n  amount() { return 1; }\n}\n")
    repo.write(
        "view.ts", 'import { Cart } from "./cart";\nexport function view(n: Cart) {\n  return [n.label.toUpperCase(), n.amount()];\n}\n'
    )
    repo.commit("getter and method")
    repo.write("cart.ts", header + "  label = 1;\n  amount = -1;\n}\n")
    repo.commit("plain fields")
    findings = review(repo.path, "HEAD~1..HEAD").findings
    members = [f for f in findings if f.rule == "member-became-value"]
    expected = {("cart.ts", 3, "warning"), ("cart.ts", 4, "warning")} if extends else {("cart.ts", 2, "warning"), ("view.ts", 3, "error")}
    assert {(f.path, f.line, f.severity) for f in members} == expected
    assert all([(e.path, e.line) for e in f.evidence] == [("view.ts", 3)] for f in members)
    assert not any(f.rule == "removed-still-referenced" for f in findings)


def test_a_base_in_another_file_can_supply_the_callable_instance_member(git_repo):
    repo = git_repo("inherited")
    repo.write("base.py", "class Base:\n    def __init__(self):\n        self.action = lambda: 5\n")
    prefix = "from base import Base\n\nclass App(Base):\n"
    repo.write("app.py", prefix + "    def action(self): return 3\n")
    repo.write("use.py", "from app import App\n\ndef use(x: App):\n    return x.action()\n")
    repo.commit("subclass method")
    repo.write("app.py", prefix + "    action = 1\n")
    repo.commit("literal on the subclass")
    result = CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--no-model", "--repo", str(repo.path), "--format", "json", "--fail-on", "error"]
    )
    assert result.exit_code == 0, result.output
    members = [f for f in json.loads(result.output)["findings"] if f["rule"] == "member-became-value"]
    assert [(f["path"], f["line"], f["severity"]) for f in members] == [("app.py", 4, "warning")]
    assert [(e["path"], e["line"]) for e in members[0]["evidence"]] == [("use.py", 4)]


@pytest.mark.parametrize(
    "before,after",
    [
        (
            "class Base:\n    def total(self): return 1\nclass Cart(Base): pass\ndef pay(c: Cart): return c.total()\n",
            "class Base:\n    total = 0\nclass Cart(Base):\n    def total(self): return 1\ndef pay(c: Cart): return c.total()\n",
        ),
        (
            "class Cart:\n    def total(self): return 1\nclass Bill:\n    def total(self): return 2\ndef pay(c: Cart): return c.total()\n",
            "class Cart:\n    total = 0\nclass Bill:\n    def total(self): return 2\ndef pay(c: Bill): return c.total()\n",
        ),
    ],
    ids=["override", "different receiver"],
)
def test_a_call_that_now_reaches_another_method_is_left_alone(git_repo, before, after):
    repo = git_repo("new_target")
    repo.write("app.py", before)
    repo.commit("original target")
    repo.write("app.py", after)
    repo.commit("call reaches another method")
    assert not any(f.rule == "member-became-value" for f in review(repo.path, "HEAD~1..HEAD").findings)


def test_only_a_public_member_with_no_local_use_gets_a_warning(git_repo):
    repo = git_repo("public")
    repo.write("pyproject.toml", "[project]\nname='shop'\nversion='1.0'\n")
    public = "__all__ = ['Cart']\n\nclass Cart:\n"
    repo.write("shop/__init__.py", public + "    def total(self): return 1\n")
    repo.write("private.py", "class Note:\n    @property\n    def label(self): return 'x'\n")
    repo.commit("old API")
    repo.write("shop/__init__.py", public + "    total = 1\n")
    repo.write("private.py", "class Note:\n    label = 'x'\n")
    repo.commit("replace both members")
    findings = review(repo.path, "HEAD~1..HEAD").findings
    assert not any(f.rule == "member-became-value" for f in findings)
    assert any(f.rule == "public-api-break" and ":Cart.total:" in f.symbol for f in findings)


def test_a_class_body_can_replace_the_literal_with_a_callable(git_repo):
    repo = git_repo("class_assignment")
    repo.write("app.py", "class Cart:\n    def total(self): return 1\n\ndef pay(c: Cart): return c.total()\n")
    repo.commit("method")
    repo.write(
        "app.py", "class Cart:\n    total = False\n    if True:\n        total = lambda self: 1\n\ndef pay(c: Cart): return c.total()\n"
    )
    repo.commit("class field reassigned")
    findings = review(repo.path, "HEAD~1..HEAD").findings
    assert all(f.severity != "error" for f in findings if f.rule == "member-became-value")


def test_a_member_value_error_is_graded_and_contradicts_a_non_breaking_claim(git_repo, tmp_path):
    repo = git_repo("member_grade")
    repo.write("cart.py", "class Cart:\n    def total(self): return 1\n\ndef pay(c: Cart): return c.total()\n")
    repo.commit("method")
    repo.write("cart.py", "class Cart:\n    total = 1\n\ndef pay(c: Cart): return c.total()\n")
    repo.commit("replace the method with a value")
    description = tmp_path / "description.md"
    description.write_text("Non-breaking change.\n")
    result = CliRunner().invoke(
        cli,
        [
            "review",
            "HEAD~1..HEAD",
            "--repo",
            str(repo.path),
            "--no-model",
            "--no-cache",
            "--format",
            "json",
            "--description",
            str(description),
        ],
    )
    assert result.exit_code == 0, result.output
    answer = json.loads(result.output)
    [issue] = [issue for issue in answer["issues"] if "is a plain value now" in issue["what"]]
    assert (issue["path"], issue["line"], issue["severity"]) == ("cart.py", 4, "high")
    [contradiction] = [finding for finding in answer["findings"] if finding["rule"] == "description-contradiction"]
    assert contradiction["severity"] == "error"
    assert any(site["fact"] == "member-became-value" for site in contradiction["evidence"])


def test_a_value_replacing_a_typescript_override_warns_about_base_calls(git_repo):
    repo = git_repo("member_override")
    repo.write("package.json", '{"name":"shop"}')
    repo.write("base.ts", "export class Base {\n  total() { return 1; }\n}\n")
    prefix = 'import { Base } from "./base";\nexport class Cart extends Base {\n'
    repo.write("cart.ts", prefix + "  total() { return 2; }\n}\n")
    repo.write("pay.ts", 'import { Base } from "./base";\nexport function pay(cart: Base) { return cart.total(); }\n')
    repo.commit("override the base method")
    repo.write("cart.ts", prefix + "  total = 0;\n}\n")
    repo.commit("replace the override with a value")
    findings = review(repo.path, "HEAD~1..HEAD").findings
    [warning] = [finding for finding in findings if finding.rule == "member-became-value"]
    assert (warning.path, warning.line, warning.severity) == ("cart.ts", 3, "warning")
    assert [(site.path, site.line) for site in warning.evidence] == [("base.ts", 2)]
