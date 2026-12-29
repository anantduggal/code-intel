"""Changed JavaScript member functions through the two-commit report."""

import json

import pytest

from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.differential import Repo
from code_intel.tests.test_commands import _type

_USE = "const lib = require('./lib')\nexport function page() {\n  return lib.run(1)\n}\n"
_FACTORY_USE = "const { make } = require('./lib')\nexport function page() {\n  return make().run(1)\n}\n"
_FORMS = {
    "exports": "exports.run = function %(params)s {\n  return x + %(n)s\n}\n",
    "module-exports": "module.exports.run = %(params)s => {\n  return x + %(n)s\n}\n",
    "object": "const api = {}\napi.run = %(params)s => {\n  return x + %(n)s\n}\nmodule.exports = api\n",
    "prototype": "function Lib() {}\nLib.prototype.run = %(params)s => {\n  return x + %(n)s\n}\nmodule.exports = new Lib()\n",
    "constructor": "function Lib() {\n  this.run = %(params)s => {\n    return x + %(n)s\n  }\n}\nmodule.exports = new Lib()\n",
    "factory": "function make() {\n  const api = {}\n  api.run = %(params)s => {\n    return x + %(n)s\n  }\n  return api\n}\nexports.make = make\n",
    "assign-pair": "Object.assign(exports, {\n  run: %(params)s => {\n    return x + %(n)s\n  },\n})\n",
    "assign-method": "Object.assign(exports, {\n  run%(params)s {\n    return x + %(n)s\n  },\n})\n",
    "descriptor": "Object.defineProperty(exports, 'run', {\n  value: function %(params)s {\n    return x + %(n)s\n  },\n})\n",
    "helper": "function put(obj, key, fn) {\n  Object.defineProperty(obj, key, { value: fn })\n}\nput(\n  exports, 'run',\n"
    "  function %(params)s {\n    return x + %(n)s\n  }\n)\n",
    "bound-name": "const perform = %(params)s => {\n  return x + %(n)s\n}\nexports.run = perform\n",
    "named-expression": "exports.run = function run%(params)s {\n  return x + %(n)s\n}\n",
    "chained": "exports.stop = exports.run = %(params)s => {\n  return x + %(n)s\n}\n",
    "chained-quoted-key": 'const api = {}\napi.run = api["a:b"] = %(params)s => {\n  return x + %(n)s\n}\nmodule.exports = api\n',
    "class-static": "class Lib {}\nLib.run = %(params)s => {\n  return x + %(n)s\n}\nmodule.exports = Lib\n",
    "function-static": "function lib() {}\nlib.run = function %(params)s {\n  return x + %(n)s\n}\nmodule.exports = lib\n",
    "async": "exports.run = async function %(params)s {\n  return x + %(n)s\n}\n",
    "generator": "exports.run = function* %(params)s {\n  yield x + %(n)s\n}\n",
    "wrapped-arrow": "exports.run = (\n  %(params)s => x + %(n)s\n)\n",
}


def _report(tmp_path, before, after, use, *, extra=None, extension="js", library=None):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}\n')
    library = library or f"lib.{extension}"
    repo.write(library, before)
    repo.write(f"use.{extension}", use)
    repo.commit("base")
    repo.write(library, after)
    for path, source in (extra or {}).items():
        repo.write(path, source)
    repo.commit("head")
    _type(repo.path, "build")
    return repo.path, json.loads(_type(repo.path, "diff-impact", "HEAD~1..HEAD", "--json"))


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("params,n", [("(x)", 2), ("(x, y)", 1)], ids=["body", "required-parameter"])
def test_installed_member_report_reads_the_callable(tmp_path, form, params, n):
    source = _FORMS[form]
    before = source % {"params": "(x)", "n": 1}
    after = source % {"params": params, "n": n}
    use = _FACTORY_USE if form == "factory" else _USE
    _, report = _report(tmp_path, before, "// member\n" + after, use)
    caller = next(row for row in report["outside_callers"] if row["name"] == "page")
    if n == 2:
        assert (caller["tier"], caller["why"]) == ("uses_it", "")
    else:
        assert caller["tier"] == "may_not_fit"
        assert "it takes 2 arguments now, and this gives 1" in caller["why"]


@pytest.mark.parametrize(
    "accessor,params,use",
    [("get", "()", "return lib.run"), ("set", "(value)", "lib.run = 3")],
)
@pytest.mark.parametrize("body_only", [True, False], ids=["body", "required-parameter"])
def test_installed_accessor_reads_its_own_declaration(tmp_path, accessor, params, use, body_only):
    before = (
        f"const api = {{}}\nObject.defineProperty(api, 'run', {{\n  {accessor}: function {params} {{\n"
        "    return 1\n  },\n})\nmodule.exports = api\n"
    )
    caller = _USE.replace("return lib.run(1)", use)
    after = (
        before.replace("return 1", "return 2")
        if body_only
        else before.replace(f"function {params}", "function (extra)" if accessor == "get" else "function (value, extra)")
    )
    _, report = _report(tmp_path, before, after, caller)
    row = next((row for row in report["outside_callers"] if row["name"] == "page"), None)
    assert row is not None, report["tiers"]
    if body_only:
        assert (row["tier"], row["why"]) == ("uses_it", "")
    else:
        assert row["tier"] == "may_not_fit"
        expected = "it takes 1 argument now, and this gives 0" if accessor == "get" else "it takes 2 arguments now, and this gives 1"
        assert expected in row["why"]


def test_reordering_getter_and_setter_does_not_swap_their_declarations(tmp_path):
    start = "const api = {}\nObject.defineProperty(api, 'run', {\n"
    getter = "  get: () => 1,\n"
    setter = "  set: (value) => {},\n"
    end = "})\nmodule.exports = api\n"
    before, after = start + getter + setter + end, start + setter + getter + end
    use = _USE.replace("return lib.run(1)", "lib.run = 3")
    path, report = _report(tmp_path, before, after, use)
    assert all(row["tier"] == "uses_it" for row in report["outside_callers"] if row["name"] == "page"), report["tiers"]
    changed = touched_symbols(path, range_diff(path, "HEAD~1..HEAD"))
    assert all(item.differs is None or not item.differs.what for item in changed.symbols)


def test_editing_the_getter_body_leaves_the_setter_out_of_the_diff(tmp_path):
    before = (
        "const api = {}\nObject.defineProperty(api, 'run', {\n"
        "  get: () => {\n    return 1\n  },\n"
        "  set: (value) => {},\n})\nmodule.exports = api\n"
    )
    use = _USE.replace("return lib.run(1)", "lib.run = 3")
    _, report = _report(tmp_path, before, before.replace("return 1", "return 2"), use)
    assert [row["name"] for row in report["changed"]] == ["run"]
    assert all(row["name"] != "page" for row in report["outside_callers"])


@pytest.mark.parametrize("form", ["exports", "factory"])
def test_installing_the_member_preserves_the_path_but_is_no_call(tmp_path, form):
    source = _FORMS[form]
    use = _FACTORY_USE + "export function takesFactory() {\n  return make()\n}\n" if form == "factory" else _USE
    _, report = _report(tmp_path, source % {"params": "(x)", "n": 1}, source % {"params": "(x)", "n": 2}, use)
    assert {row["name"] for row in report["outside_callers"]} == {"page"}, report["outside_callers"]
    if form == "factory":
        assert any(row["name"] == "takesFactory" for rows in report["tiers"].values() for row in rows)


def test_a_node_script_without_an_extension_only_reports_the_call(tmp_path):
    source = "#!/usr/bin/env node\n" + _FORMS["exports"] % {"params": "(x)", "n": 1}
    use = _USE.replace("./lib", "./bin/tool")
    _, report = _report(tmp_path, source, source.replace("x + 1", "x + 2"), use, library="bin/tool")
    assert {row["name"] for row in report["outside_callers"]} == {"page"}, report["outside_callers"]


def test_the_installation_holder_is_still_a_caller_if_it_actually_calls(tmp_path):
    source = _FORMS["object"] + "api.run(0)\n"
    _, report = _report(tmp_path, source % {"params": "(x)", "n": 1}, source % {"params": "(x)", "n": 2}, _USE)
    assert {row["name"] for row in report["outside_callers"]} == {"lib.js", "page"}
    module = next(row for row in report["outside_callers"] if row["name"] == "lib.js")
    assert [line for line, *_ in module["called_at"]] == [6]


def test_installation_does_not_make_an_edited_call_look_outside_the_diff(tmp_path):
    source = _FORMS["object"] + "api.run(0)\n"
    before = source % {"params": "(x)", "n": 1}
    after = (source % {"params": "(x)", "n": 2}).replace("api.run(0)", "api.run(1)")
    _, report = _report(tmp_path, before, after, _USE)
    assert {row["name"] for row in report["outside_callers"]} == {"page"}


@pytest.mark.parametrize(
    "source,use",
    [
        ("function run(x) { return x + 1 }\nexports.run = run\n", _USE),
        ("function run(x) { return x + 1 }\nmodule.exports.run = run\n", _USE),
        ("const run = (x) => x + 1\nexports.run = run\n", _USE),
        ("function run(x) { return x + 1 }\nmodule.exports = run\n", _USE.replace("lib.run(1)", "lib(1)")),
    ],
)
@pytest.mark.parametrize("before_text,after_text", [("x + 1", "x + 2"), ("(x)", "(x, y)")])
def test_commonjs_exporting_a_named_function_is_not_its_caller(tmp_path, source, use, before_text, after_text):
    _, report = _report(tmp_path, source, source.replace(before_text, after_text), use)
    assert {row["name"] for row in report["outside_callers"]} == {"page"}


@pytest.mark.parametrize("edit", ["default", "rename", "remove", "move"])
def test_two_commit_changes_to_an_installed_export(tmp_path, edit):
    before = _FORMS["exports"] % {"params": "(x)", "n": 1}
    use = _USE.replace("const lib = require('./lib')", "import * as lib from './lib'")
    if edit == "move":
        use = _USE
    after, extra = {
        "default": (before.replace("(x)", "(x, y = 1)"), {}),
        "rename": (before.replace("exports.run", "exports.stop"), {}),
        "remove": ("exports.other = 1\n", {}),
        "move": ("module.exports = require('./moved')\n", {"moved.js": before.replace("x + 1", "x + 2")}),
    }[edit]
    path, report = _report(tmp_path, before, after, use, extra=extra)
    if edit in {"rename", "remove"}:
        assert {(row["file_path"], line) for symbol in report["removed"] for row in symbol["referenced_by"] for line in row["lines"]} == {
            ("use.js", 3)
        }
        reviewed = json.loads(_type(path, "review", "HEAD~1..HEAD", "--no-model", "--format", "json"))
        assert any(finding["rule"] == "removed-still-referenced" for finding in reviewed["findings"])
    else:
        assert any(row["name"] == "page" and row["tier"] == "uses_it" for row in report["outside_callers"]), report["tiers"]
        assert not any(row["name"] == "page" and row["tier"] != "uses_it" for row in report["outside_callers"])


@pytest.mark.parametrize("edit,tier", [("body", "uses_it"), ("parameter", "will_break"), ("rename", "uses_it")])
def test_a_typescript_constructor_installation_keeps_its_outside_caller(tmp_path, edit, tier):
    before = "export class Box {\n  constructor() {\n    this.tool = { run: (x: number) => x + 1 }\n  }\n}\n"
    after = {
        "body": before.replace("x + 1", "x + 2"),
        "parameter": before.replace("x: number", "x: number, y: number"),
        "rename": before.replace("run:", "go:"),
    }[edit]
    use = "import { Box } from './lib';\nexport function page() { return new Box().tool.run(1); }\n"
    path, report = _report(tmp_path, before, after, use, extension="ts")
    assert [(r["name"], r["tier"]) for r in report["outside_callers"] if r["name"] == "page"] == [("page", tier)]
    if edit == "rename":
        reviewed = json.loads(_type(path, "pr", "--base", "HEAD~1", "--head", "HEAD", "--json"))
        assert any(r["name"] == "page" for r in reviewed["outside_callers"])
        assert any(finding["rule"] == "removed-still-referenced" for finding in reviewed["findings"])


@pytest.mark.parametrize("edit", ["body", "parameter", "rename"])
def test_a_typescript_constructor_with_an_any_field_keeps_the_builder(tmp_path, edit):
    before = "export class Box { tool: any; constructor() { this.tool = { run: (x: number) => x + 1 }; } }\n"
    after = {
        "body": before.replace("x + 1", "x + 2"),
        "parameter": before.replace("x: number", "x: number, y: number"),
        "rename": before.replace("run:", "go:"),
    }[edit]
    use = "import { Box } from './lib';\nexport function use() { return new Box().tool.run(1); }\n"
    path, _ = _report(tmp_path, before, after, use, extension="ts")
    reviewed = json.loads(_type(path, "pr", "--base", "HEAD~1", "--head", "HEAD", "--json"))
    assert any(row["name"] == "use" for row in reviewed["outside_callers"]), reviewed["tiers"]


@pytest.mark.parametrize(
    "field,change",
    [
        ("tool: any;", ", stop: () => 0"),
        ("tool: { run: (x: number) => number; stop?: () => number };", ", stop: () => 0"),
        ("tool: any; log: any;", "; this.log = { say: () => 0 }"),
    ],
)
def test_a_constructor_adding_a_member_keeps_existing_builders_compatible(tmp_path, field, change):
    before = f"export class Box {{ {field} name = 'box'; constructor() {{ this.tool = {{ run: (x: number) => x + 1 }}; }} }}\n"
    after = before.replace("x + 1 }", f"x + 1{change} }}") if change.startswith(",") else before.replace("x + 1 };", f"x + 1 }}{change};")
    use = "import { Box } from './lib';\nexport function use() { return new Box().name; }\n"
    _, report = _report(tmp_path, before, after, use, extension="ts")
    assert [(row["name"], row["tier"]) for row in report["outside_callers"] if row["name"] == "use"] == [("use", "uses_it")]


@pytest.mark.parametrize("edit", ["body", "parameter", "rename"])
def test_a_typescript_method_installation_keeps_its_outside_caller(tmp_path, edit):
    before = "export class Box { tool: any; open(): any { this.tool = { run: (x: number) => x + 1 }; return this; } }\n"
    after = {
        "body": before.replace("x + 1", "x + 2"),
        "parameter": before.replace("x: number", "x: number, y: number"),
        "rename": before.replace("run:", "go:"),
    }[edit]
    use = "import { Box } from './lib';\nexport function use() { return new Box().open().tool.run(1); }\n"
    path, _ = _report(tmp_path, before, after, use, extension="ts")
    report = json.loads(_type(path, "pr", "--base", "HEAD~1", "--head", "HEAD", "--json"))
    assert [(row["name"], row["tier"]) for row in report["outside_callers"] if row["name"] == "use"] == [("use", "uses_it")]
