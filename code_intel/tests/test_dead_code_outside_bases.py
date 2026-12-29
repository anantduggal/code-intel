"""TypeScript and JavaScript: what a base from outside of the project may call is not called dead. React calls the methods of a class
component, Node those of a stream, the browser those of a custom element, and no line of the project says so."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

PACKAGE = '{"name": "shop", "private": true, "dependencies": {"react": "18", "ws": "8"}}'


def _verdicts(repo: Path, files: dict[str, str]) -> dict[str, tuple[str, str]]:
    graph: KnowledgeGraph = build_graph(repo, {"package.json": PACKAGE, **files})
    said = {n.id.split(":")[1]: n.metadata or {} for n in graph.iter_nodes() if n.kind.value == "Method"}
    return {name: (found["dead_status"], found.get("dead_reason") or found.get("alive_reason") or "") for name, found in said.items()}


# each holds a class Panel, whose method onIt nothing in the project calls
OUTSIDE = {
    "a member of a default import": "import React from 'react';\nexport class Panel extends React.Component<any, any> { onIt() { return 1; } }",
    "a member of a namespace": "import * as React from 'react';\nexport class Panel extends React.Component { onIt() { return 1; } }",
    "by its name": "import { PureComponent } from 'react';\nexport class Panel extends PureComponent<any> { onIt() { return 1; } }",
    "by another name": "import { Component as Base } from 'react';\nexport class Panel extends Base { onIt() { return 1; } }",
    "a default import": "import WebSocket from 'ws';\nexport class Panel extends WebSocket { onIt() { return 1; } }",
    "of Node": "import { Transform } from 'node:stream';\nexport class Panel extends Transform { onIt() { return 1; } }",
    "of the browser": "export class Panel extends HTMLElement { onIt() { return 1; } }",
    "by require": "const { Transform } = require('stream');\nclass Panel extends Transform { onIt() { return 1; } }\nmodule.exports = { Panel };",
    "a static one": "import React from 'react';\nexport class Panel extends React.Component { static onIt() { return 1; } }",
    "an arrow function in a field": "import React from 'react';\nexport class Panel extends React.Component { onIt = () => 1; }",
    "in a function": "import React from 'react';\nexport function Panel() { class Inner extends React.Component { onIt() { return 1; } } return new Inner({}); }",
    "what a call gives": "import { EventEmitter } from 'node:events';\nimport { mixin } from 'ws';\nexport class Panel extends mixin(EventEmitter) { onIt() { return 1; } }",
    "a type that it says it has": "import type { Plugin } from 'ws';\nexport class Panel implements Plugin { onIt() { return 1; } }",
}


@pytest.mark.parametrize("name", OUTSIDE)
def test_a_method_that_an_outside_base_may_call_is_not_dead(tmp_path: Path, name: str) -> None:
    ending = "js" if "require(" in OUTSIDE[name] else "tsx"
    use = "const { Panel } = require('./panel');" if ending == "js" else "import { Panel } from './panel';"
    said = _verdicts(tmp_path, {f"src/panel.{ending}": OUTSIDE[name] + "\n", f"src/main.{ending}": f"{use}\nnew Panel();\n"})
    assert [status for method, (status, _) in said.items() if method.endswith("onIt")] == ["alive"], said


def test_an_error_boundary(tmp_path: Path) -> None:
    """The one thing that React has only as a class, and what only its methods call."""
    guard = """import React from 'react';
export class Guard extends React.Component<any, any> {
  static getDerivedStateFromError() { return { bad: true }; }
  componentDidCatch(error: Error) { this.report(error); }
  report(error: Error) { console.log(error); }
  render() { return this.props.children; }
}
"""
    main = "import { Guard } from './guard';\nexport const app = <Guard />;\nconsole.log(app);\n"
    said = _verdicts(tmp_path, {"src/guard.tsx": guard, "src/main.tsx": main})
    assert {name: status for name, (status, _) in said.items()} == dict.fromkeys(said, "alive")
    assert len(said) == 4
    assert said["Guard.componentDidCatch"][1] == "alive_override: may override a method of Component of react (defined outside the repo)"


# what stands in src/base.ts, and the head of the class that is built on it
BETWEEN = {
    "a class": ("import React from 'react';\nexport class Base extends React.Component {}", "extends Base"),
    "a type": ("import type { Plugin } from 'ws';\nexport interface Base extends Plugin {}", "implements Base"),
    "a name that is passed on": ("export { Component as Base } from 'react';", "extends Base"),
    "a file that passes on all": ("export * from 'react';", "extends Base"),
    "what a call made": ("import { mixin } from 'ws';\nexport const Base = mixin(Object);", "extends Base<string>"),
}


@pytest.mark.parametrize("name", BETWEEN)
def test_a_file_of_the_project_between(tmp_path: Path, name: str) -> None:
    base, head = BETWEEN[name]
    panel = f"import {{ Base }} from './base';\nexport class Panel {head} {{ onIt() {{ return 1; }} }}\n"
    said = _verdicts(
        tmp_path, {"src/base.ts": f"{base}\n", "src/panel.ts": panel, "src/main.ts": "import { Panel } from './panel';\nnew Panel();\n"}
    )
    assert said["Panel.onIt"][0] == "alive"


# what a plug-in knows of a framework's class is what the framework calls by its own rules, not what the base calls
CLAIMED = {
    "Next's document": (
        "pages/_document.tsx",
        "import Document from 'next/document';\nexport default class Doc extends Document { static onIt() { return 1; } render() { return <p />; } }\n",
    ),
    "a page of Next": (
        "pages/index.tsx",
        "import React from 'react';\nexport default class Page extends React.Component { onIt() { return 1; } render() { return <p />; } }\n",
    ),
    "a worker of Nest": (
        "src/mail.ts",
        "import { Processor, WorkerHost } from '@nestjs/bullmq';\n@Processor('mail')\nexport class Mail extends WorkerHost { onIt() { return 1; } }\n",
    ),
    "a guard of Nest": (
        "src/guard.ts",
        "import { Injectable } from '@nestjs/common';\nimport { AuthGuard } from '@nestjs/passport';\n@Injectable()\n"
        "export class Guard extends AuthGuard('jwt') { onIt() { return 1; } }\n",
    ),
}


@pytest.mark.parametrize("name", CLAIMED)
def test_a_class_that_a_plug_in_knows(tmp_path: Path, name: str) -> None:
    path, text = CLAIMED[name]
    needs = {"next": "15", "react": "18", "@nestjs/core": "11", "@nestjs/common": "11", "@nestjs/bullmq": "11", "@nestjs/passport": "11"}
    said = _verdicts(tmp_path, {"package.json": json.dumps({"name": "shop", "private": True, "dependencies": needs}), path: text})
    assert [status for method, (status, _) in said.items() if method.endswith("onIt")] == ["alive"], said


def test_what_a_framework_calls_keeps_its_reason(tmp_path: Path) -> None:
    """A review finds the ways into a program by it."""
    text = "import { CanActivate, Injectable } from '@nestjs/common';\n@Injectable()\nexport class Guard implements CanActivate { canActivate() { return true; } }\n"
    needs = json.dumps({"name": "shop", "private": True, "dependencies": {"@nestjs/core": "11", "@nestjs/common": "11"}})
    status, reason = _verdicts(tmp_path, {"package.json": needs, "src/guard.ts": text})["Guard.canActivate"]
    assert status == "alive" and reason.startswith("alive_framework: nestjs")


# how a CommonJS module gives its one class, and how another asks for it
WHOLE = {
    "by its name": ("", "const Base = require('./model');"),
    "passed on": ("module.exports = require('./own');\n", "const Base = require('./model');"),
    "with the short name, too": (
        "const Model = require('./own');\nexports = module.exports = Model;\n",
        "const Base = require('./model');",
    ),
    "to a module of today": ("", "import Base from './model';"),
}


@pytest.mark.parametrize("above", ["", "extends require('events') "])
@pytest.mark.parametrize("name", WHOLE)
def test_a_base_that_is_all_that_a_module_gives(tmp_path: Path, name: str, above: str) -> None:
    """One of the project's own keeps nothing, unless it stands on one from outside itself."""
    passes_on, ask = WHOLE[name]
    own = f"class Model {above}{{ other() {{ return 1; }} }}\nmodule.exports = Model;\n"
    is_esm = ask.startswith("import")
    user = f"{ask}\n{'export ' if is_esm else ''}class User extends Base {{ onIt() {{ return 1; }} }}\n" + (
        "" if is_esm else "module.exports = { User };\n"
    )
    main = "import { User } from './user';\nnew User();\n" if is_esm else "const { User } = require('./user');\nnew User();\n"
    said = _verdicts(tmp_path, {"src/own.js": own, "src/model.js": passes_on or own, "src/user.js": user, "src/main.js": main})
    assert said["User.onIt"][0] == ("alive" if above else "dead"), said


@pytest.mark.parametrize(
    ("head", "reason"),
    [
        ("import WebSocket from 'ws';\nexport class Panel extends WebSocket", "ws (defined outside the repo)"),
        ("import * as ws from 'ws';\nexport class Panel extends ws.Server", "Server of ws (defined outside the repo)"),
        ("export class Panel extends HTMLElement", "HTMLElement (defined outside the repo)"),
        ("class Own {}\nexport class Panel extends mixin(Own)", "mixin(Own) (which cannot be followed)"),
    ],
)
def test_the_reason_names_the_base(tmp_path: Path, head: str, reason: str) -> None:
    said = _verdicts(
        tmp_path,
        {"src/panel.ts": f"{head} {{ onIt() {{ return 1; }} }}\n", "src/main.ts": "import { Panel } from './panel';\nnew Panel();\n"},
    )
    assert said["Panel.onIt"] == ("alive", f"alive_override: may override a method of {reason}")


def test_an_update_says_what_a_full_build_says(tmp_path: Path) -> None:
    head = "import { Component } from 'react';\nimport { Own } from './own';\n"
    files = {
        "package.json": PACKAGE,
        "src/own.ts": "export class Own { other() { return 1; } }\n",
        "src/panel.ts": head + "export class Panel { onIt() { return 1; } }\n",
        "src/main.ts": "import { Panel } from './panel';\nnew Panel();\n",
        **{f"src/beside{n}.ts": f"export const n{n} = {n};\n" for n in range(9)},
    }
    steps = [
        ("a base from outside", "src/panel.ts", head + "export class Panel extends Component { onIt() { return 1; } }\n", "alive"),
        ("one of the project", "src/panel.ts", head + "export class Panel extends Own { onIt() { return 1; } }\n", "dead"),
        ("which gets one itself", "src/own.ts", "import { Component } from 'react';\nexport class Own extends Component {}\n", "alive"),
        ("and has none again", "src/own.ts", "export class Own {}\n", "dead"),
    ]
    edits = [(name, lambda repo, at=at, text=text: repo.write(at, text)) for name, at, text, _ in steps]
    done = run_replay(tmp_path, edits, initial_files=files)
    said = [(n.metadata or {})["dead_status"] for step in done for n in step.incremental.iter_nodes() if n.name == "onIt"]
    assert said == [status for *_, status in steps]
    assert [step.name for step in done if step.db_diff] == []


def test_a_class_below_such_a_one(tmp_path: Path) -> None:
    files = {
        "src/base.ts": "import React from 'react';\nexport abstract class Base extends React.Component { shared() { return 1; } }\n",
        "src/page.ts": "import { Base } from './base';\nexport class Page extends Base { componentDidMount() { return 1; } }\n",
        "src/main.ts": "import { Page } from './page';\nnew Page();\n",
    }
    said = _verdicts(tmp_path, files)
    assert (said["Page.componentDidMount"][0], said["Base.shared"][0]) == ("alive", "alive")


# each holds a class Panel whose method onIt no base can call
INSIDE = {
    "no base": "export class Panel { onIt() { return 1; } }",
    "a base of the project": "class Component { other() { return 1; } }\nexport class Panel extends Component { onIt() { return 1; } }",
    "a type of the project": "interface Plugin { other?(): number }\nexport class Panel implements Plugin { onIt() { return 1; } }",
    "a private one": "import React from 'react';\nexport class Panel extends React.Component { private onIt() { return 1; } }",
    "one that only the class can see": "import React from 'react';\nexport class Panel extends React.Component { #onIt() { return 1; } }",
}


@pytest.mark.parametrize("name", INSIDE)
def test_one_that_no_outside_base_can_call_stays_dead(tmp_path: Path, name: str) -> None:
    files = {"src/panel.ts": INSIDE[name] + "\n", "src/main.ts": "import { Panel } from './panel';\nnew Panel();\n"}
    said = _verdicts(tmp_path, files)
    assert [status for method, (status, _) in said.items() if method.endswith("onIt")] == ["dead"], said


def test_of_two_outside_bases_every_build_names_the_same_one(tmp_path: Path) -> None:
    """Eight classes of one form: what hangs on the hash of their names is not the same for all of them. An edit takes a base away, the next brings it back."""
    some = range(8)
    both = "from one import {one}\nfrom two import {two}\n\n\n" + "\n\n".join(
        f"class Both{i}(One{i}, Two{i}):\n    def onIt(self):\n        return 1\n" for i in some
    )
    python = both.format(one=", ".join(f"One{i}" for i in some), two=", ".join(f"Two{i}" for i in some))
    names = [", ".join(f"{side}{i}" for i in some) for side in ("One", "Two")]
    script = f"import type {{ {names[0]} }} from './one';\nimport type {{ {names[1]} }} from './two';\n"
    script += "".join(f"export class Both{i} implements One{i}, Two{i} {{ onIt() {{ return 1; }} }}\n" for i in some)
    files = {
        "package.json": PACKAGE,
        "one.py": "from flask import Flask\n" + "".join(f"\n\nclass One{i}(Flask):\n    pass\n" for i in some),
        "two.py": "from celery import Celery\n" + "".join(f"\n\nclass Two{i}(Celery):\n    pass\n" for i in some),
        "both.py": python,
        "src/one.ts": "import type { Plugin } from 'ws';\n" + "".join(f"export interface One{i} extends Plugin {{}}\n" for i in some),
        "src/two.ts": "import type { Other } from 'react';\n" + "".join(f"export interface Two{i} extends Other {{}}\n" for i in some),
        "src/both.ts": script,
        **{f"rest{i}.py": f"def rest{i}():\n    return {i}\n" for i in some},
    }
    fewer = {"both.py": python.replace("(One0, Two0)", "(Two0)"), "src/both.ts": script.replace("implements One0, Two0", "implements Two0")}

    def writing(new: dict[str, str]) -> Callable[[Repo], None]:
        def write(repo: Repo) -> None:
            for path, text in new.items():
                repo.write(path, text)

        return write

    def named(graph: KnowledgeGraph) -> dict[str, str]:
        return {n.id: (n.metadata or {})["alive_reason"] for n in graph.iter_nodes() if n.name.endswith("onIt")}

    done = run_replay(tmp_path, [("fewer", writing(fewer)), ("back", writing(files))], initial_files=files)
    assert [step.name for step in done if not step.incremental_path_taken or named(step.incremental) != named(step.full)] == []
    by_language = {ending: {why for at, why in named(done[-1].incremental).items() if f"both.{ending}:" in at} for ending in ("py", "ts")}
    assert {ending: len(reasons) for ending, reasons in by_language.items()} == {"py": 1, "ts": 1}, by_language
