"""How a JavaScript or TypeScript project runs some of its test files: by its own ``test`` script in package.json.

The files stand behind the script then, and so behind its last command. That is right only where this command is a test program that
takes files, by its own documentation (`_TAKES_FILES`). Of any other nobody knows what it does with them: it could leave them out and
be green. There a file that imports ``node:test`` or ``bun:test`` runs by itself, as every such file can, and for others it is the whole
script, which the command says. What a script means is not read: only which command is its last one, through ``npm run unit``, too.

A test that has its ``test`` or ``expect`` from ``@playwright/test``, through files of the project, too, runs with Playwright where the script
starts another test program; where an import leads is what the graph says. Playwright takes its settings from the folder where it is started,
and only the files below their ``testDir``: so it is started beside the settings that take this file, the nearest first.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Collection, Iterable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from tree_sitter import Parser

from code_intel.mcp.formatting import in_code, shell_word
from pipeline.frameworks.tsast import as_call, string_value, walk
from pipeline.globs import Glob
from pipeline.languages.of_file import as_text_says
from pipeline.ts_parser import language_of
from pipeline.tsconfig import strip_jsonc

if TYPE_CHECKING:
    from code_intel.review.ts_names import OthersRead

#: Program, and the word that it needs behind it -> where its documentation says that test files can be given as arguments.
_TAKES_FILES = {
    ("vitest", ""): "https://vitest.dev/guide/cli",
    ("jest", ""): "https://jestjs.io/docs/cli",
    ("mocha", ""): "https://mochajs.org/running/cli/",
    ("ava", ""): "https://github.com/avajs/ava/blob/main/docs/05-command-line.md",
    ("tap", ""): "https://node-tap.org/cli/",
    ("jasmine", ""): "https://jasmine.github.io/setup/nodejs.html",
    ("tape", ""): "https://github.com/tape-testing/tape",
    ("qunit", ""): "https://qunitjs.com/cli/",
    ("node", "--test"): "https://nodejs.org/api/test.html",
    ("tsx", "--test"): "https://tsx.is/node-enhancement#test-runner",
    ("bun", "test"): "https://bun.sh/docs/cli/test",
    ("playwright", "test"): "https://playwright.dev/docs/test-cli",
}
#: Module -> where its test program's documentation says which functions get the name of a test or of a block of tests first, and these, each with
#: its members of which the same holds, ``it.only("name")``. One with brackets is called before that, ``it.each(table)("name")``. ``default``:
#: what the module gives as a whole, ``import test from "ava"``.
NAMED = {
    "vitest": (
        "https://vitest.dev/api/",
        {
            "test it": "only skip todo concurrent fails describe suite each() for() skipIf() runIf()",
            "describe suite": "only skip todo concurrent shuffle each() for() skipIf() runIf()",
        },
    ),
    "@jest/globals": (
        "https://jestjs.io/docs/api",
        {"describe fdescribe xdescribe": "only skip each()", "test it fit xit xtest": "only skip todo failing concurrent each()"},
    ),
    "mocha": ("https://mochajs.org/interfaces/bdd/", {"describe context it specify": "only skip"}),
    "ava": (
        "https://github.com/avajs/ava/blob/main/docs/01-writing-tests.md",
        {"default": "serial only skip todo failing skipIf() runIf()"},
    ),
    "tap": ("https://node-tap.org/basics/", {"default": "test"}),
    "jasmine": ("https://jasmine.github.io/api/edge/global", {"describe fdescribe xdescribe it fit xit": ""}),
    "tape": ("https://github.com/tape-testing/tape", {"default": "only skip"}),
    "qunit": ("https://qunitjs.com/api/QUnit/module/", {"QUnit default": "test module only skip todo if"}),
    "node:test": ("https://nodejs.org/api/test.html", {"default test it describe suite": "only skip todo"}),
    "bun:test": (
        "https://bun.sh/docs/test/writing",
        {
            "test": "only skip todo failing each() for() if() runIf() skipIf() todoIf()",
            "describe": "only each() for() if() skipIf() todoIf()",
        },
    ),
    "@playwright/test": (
        "https://playwright.dev/docs/api/class-test",
        {"test": "only skip fixme fail describe serial parallel step"},
    ),
    "Deno": ("https://docs.deno.com/api/deno/~/Deno.test", {"Deno": "test only ignore each()"}),  # no module: it is there in each file
}
#: Each name that can stand right before the title.
NAMING = frozenset(
    name.removesuffix("()") for _, words in NAMED.values() for them, more in words.items() for name in f"{them} {more}".split()
)
# What reads a file's name as a pattern. Folders as ``app/[slug]`` and ``app/(shop)`` are routes in several web frameworks, and no match can be
# green. Of the others the documentation says that they take plain text, or does not say it.
_BY_EXPRESSION = frozenset({"jest", "playwright"})  # "treated as a regular expression", the pages above say
_BY_GLOB = frozenset({"node", "tsx"})  # "Glob patterns follow the behavior of glob(7)": of its signs ``[`` alone does not match itself
# Programs that start the one that is named behind them, with what stands behind that.
_LAUNCHERS = frozenset({"npx", "bunx", "yarn", "pnpm", "env", "cross-env", "dotenv", "c8", "nyc", "xargs"})
_MANAGERS = frozenset({"npm", "yarn", "pnpm", "bun"})
_ELSEWHERE = re.compile(r"-w|-C|-F|-r|--(workspaces?|prefix|dir|cwd|filter|recursive)(=.*)?")  # their options that name another package
# Options of node that take the next word as their value (https://nodejs.org/api/cli.html), and those whose value is the program itself.
_WITH_VALUE = frozenset(
    {
        *("-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions", "--env-file", "--env-file-if-exists"),
        *(
            "--input-type",
            "--title",
            "--icu-data-dir",
            "--openssl-config",
            "--watch-path",
            "--max-http-header-size",
            "--unhandled-rejections",
        ),
    }
)
_CODE = frozenset({"-e", "--eval", "-p", "--print", "-pe"})
#: The module that a test file imports -> what runs it by itself.
_BY_IMPORT = {"node:test": "node --test", "bun:test": "bun test"}
_UNIT_TESTS = frozenset({*_BY_IMPORT, "vitest", "@jest/globals"})  # who imports one of these is for no other program
_PLAYWRIGHT = "npx playwright test"
_SETTINGS = re.compile(r"playwright(?P<other>.*)\.config\.[cm]?[jt]s")
_LOCKS = (("pnpm-lock.yaml", "pnpm test"), ("yarn.lock", "yarn test"), ("bun.lock", "bun run test"), ("package-lock.json", "npm test --"))
_NONE = 'echo "Error: no test specified" && exit 1'  # what ``npm init`` writes


class Files(Protocol):
    """The project's files: `code_intel.advanced.tests_for.Source`."""

    def lines(self, path: str) -> list[str]: ...

    def has(self, path: str) -> bool: ...

    def beside(self, folder: str) -> list[str]: ...

    def leads(self, path: str, specifier: str) -> str | None: ...


class Way(NamedTuple):
    """How a file is tested: the folder, the command before its name (without one: the command of before), and what the reader has to know, in a
    sentence of its own: what stands behind a command on its line goes to the program in some shells."""

    folder: str
    command: str
    note: str = ""
    named: bool = True  # False: the command runs without the name of the file
    together: bool = True  # False: one command for each file
    program: str = ""  # the one that reads the name, where it is known
    target: str = ""  # an emitted test, relative to folder
    after: str = ""  # a lifecycle hook after the names


def commands(paths: Iterable[str], files: Files) -> dict[str, str]:
    """The commands that run these test files, one for each package and way to run them, each with what its reader has to know."""
    from code_intel.review.ts_names import files_once  # review imports this module

    groups: dict[tuple[Way, str], list[str]] = {}
    others = files_once(lambda at: "\n".join(files.lines(at)))
    for path in paths:
        way = _way(path, files, others)
        name = way.target or (path[len(way.folder) + 1 :] if way.folder else path)
        way = way._replace(target="")
        groups.setdefault((way, "" if way.together else name), []).append(name)
    out: dict[str, str] = {}
    for (way, _), names in groups.items():
        if way.command:
            given = f"{way.command} {_given(names, way.program)}" if way.named else way.command
            out[_from(way.folder, given + way.after)] = way.note
        else:  # where no script says it, one of the two that most projects have
            other = in_code(_from(way.folder, f"npx jest {_given(names, 'jest')}"))
            out[_from(way.folder, f"npx vitest run {_given(names, way.program)}")] = f"Or, if the project uses jest: {other}"
    return out


def _from(folder: str, command: str) -> str:
    return f"(cd {shell_word(folder)} && {command})" if folder else command


def named_by(word: str, members: Collection[str], module: str = "") -> bool:
    """Whether the first argument of this function, with these members behind it (`NAMED`), is the name of a test or of a block: of what a
    ``module`` gives by this word, or of a word that stands in a file without an import."""
    known = [
        set(more.split()) for of, (_, words) in NAMED.items() if module in ("", of) for them, more in words.items() if word in them.split()
    ]
    return bool(known) and set(members) <= set().union(*known)


def _given(names: list[str], program: str) -> str:
    """The names of files as this program and a shell take them, each for itself alone."""
    if program in _BY_EXPRESSION:
        names = [re.sub(r"[][(){}*+?^$|\\]", r"\\\g<0>", name) for name in names]
    elif program in _BY_GLOB:
        names = [name.replace("[", "[[]") for name in names]
    return " ".join(map(shell_word, names))


def _way(path: str, files: Files, others: OthersRead) -> Way:
    folders = [folder for folder in _folders(path) if files.has(_in(folder, "package.json"))]
    imported = _imported(path, "\n".join(files.lines(path)))
    own = next((command for name, command in _BY_IMPORT.items() if name in imported), "")
    by_itself = Way((folders or [""])[0], own, program=_takes_files(own.split())) if own else Way("", "")
    if not _UNIT_TESTS & imported and _is_for_playwright(path, files, others, by_name="@playwright/test" in imported):
        by_itself = _with_settings(path, files) or Way((folders or [""])[0], _PLAYWRIGHT, program="playwright")
    identified = (imported & _UNIT_TESTS) or (imported & NAMED.keys())
    programs = {name for name, _ in _TAKES_FILES}
    runner = by_itself.program or next(
        (name for module in sorted(identified) if (name := module.partition("/")[0].removeprefix("@")) in programs),
        "",
    )
    for folder in folders:
        scripts = _scripts(_in(folder, "package.json"), files)
        manager = next(
            (command for above in _folders(_in(folder, "x")) for lock, command in _LOCKS if files.has(_in(above, lock))), "npm test --"
        )
        if (script := scripts.get("test", "")) in ("", _NONE):
            if folder == folders[0] and not by_itself.command:
                named = [
                    (name, program)
                    for name in scripts
                    if name != "test" and (program := _takes_files(_last_command(scripts, name))) and runner in ("", program)
                ]
                if len(named) == 1:
                    name, program = named[0]
                    executable = manager.partition(" ")[0]
                    end = " --" if executable == "npm" else ""
                    return Way(folder, f"CI=true {executable} run {shell_word(name)}{end}", program=program)
            continue
        if folder != folders[0] and re.search(r"(?<![\w./-])test(?![\w./-])", script):
            break  # ``turbo run test``, ``npm test --workspaces``: it starts the script of this name in each package, and here is none
        # with CI set vitest does not stay open and watch (https://vitest.dev/config/watch)
        whole = Way(folder, f"CI=true {manager}")
        last = _last_command(scripts)
        taken = _takes_files(last)
        if plan := _compound_way(path, folder, runner, scripts, files, manager.partition(" ")[0]):
            return plan
        if by_itself.program == "playwright" and taken not in ("", "playwright"):
            break  # the script starts the project's other tests
        # the shell that starts a script reads such a name as a pattern, too, so that nothing stands for itself in both
        by_glob = taken in _BY_GLOB and "[" in path[len(folder) :]
        if taken and not by_glob:
            return whole._replace(program=taken)
        whole = whole._replace(command=whole.command.removesuffix(" --"), named=False)
        before, program = _node(last)
        if program and _in(folder, posixpath.normpath(program)) == path:
            return whole
        if by_itself.program in ("node", "bun") and not by_glob:
            note = f"It runs by itself, without the rest of the test script: {in_code(' '.join(script.split()))}"
            if before and by_itself.program == "node":
                return Way(folder, before, note, together=False)
            return by_itself._replace(folder=folder, note=note, together=False)
        why = "a name with [ in it is a pattern to it" if by_glob else "it takes no names of files"
        return whole._replace(note=f"This is the whole test script: {why}, so it says nothing of a file that it does not run")
    if not by_itself.command and runner:
        command = f"npx {runner}" + (" run" if runner == "vitest" else "")
        return Way((folders or [""])[0], command, program=runner)
    return by_itself


def _compound_way(path: str, folder: str, runner: str, scripts: dict[str, str], files: Files, manager: str) -> Way | None:
    steps = _shell_steps(scripts["test"], only_sequence=True)
    if len(steps) < 2 or not all(steps):
        return None
    commands = [_script_at(scripts, step, ("test",)) for step in steps]
    runners = [_takes_files(command) for command in commands]
    if runner and runners.count(runner) == 1 and sum(bool(name) for name in runners) > 1:
        at = runners.index(runner)
        prep = [step for step, name in zip(steps[:at], runners[:at]) if not name]
        run = steps[at]
        if runner == "vitest" and (planned := _narrow_vitest(path, folder, prep, run, commands[at], scripts, manager)):
            return planned
        words = _without_settings(run)
        if words[0] == "npm" and "--" not in words:
            run = [*run, "--"]
        elif _takes_files(run):
            run = _exec_runner(run, manager)
        return Way(folder, _sequence([*prep, run]), program=runner)
    if runners[-1] == "node" and steps[-1] == commands[-1]:
        prefix, pattern = _node(steps[-1])
        if pattern and steps[-1][-1] == pattern and (target := _compiled_test(path, folder, pattern, commands[:-1], files)):
            return Way(folder, f"{_sequence(steps[:-1])} && CI=true {prefix}", program="node", target=target)
    return None


def _narrow_vitest(
    path: str, folder: str, prep: list[list[str]], run: list[str], command: list[str], scripts: dict[str, str], manager: str
) -> Way | None:
    """Vitest combines path filters with OR, so its existing path selectors must be replaced."""
    words = _without_settings(command)
    if not words or words[0] != "vitest":
        return None
    start = 2 if words[1:2] == ["run"] else 1
    end = next((at for at in range(start, len(words)) if words[at].startswith("-")), len(words))
    if start == end:
        return None
    relative = path[len(folder) + 1 :] if folder else path
    if not any(part.removeprefix("./") in relative for part in words[start:end]):
        return None
    narrowed = [*command[: len(command) - len(words)], *words[:start], *words[end:]]
    invocation = _without_settings(run)
    if invocation[:2] == ["npm", "run"] and len(invocation) > 2:
        script = invocation[2]
        internal = _shell_steps(scripts.get(script, ""), only_sequence=True)
        if not internal or not all(internal):
            return None
        setting = run[: len(run) - len(invocation)]
        if f"pre{script}" in scripts:
            prep = [*prep, [*setting, "npm", "run", f"pre{script}"]]
        post = f" && {_sequence([[*setting, 'npm', 'run', f'post{script}']])}" if f"post{script}" in scripts else ""
        forwarded = invocation[invocation.index("--") + 1 :] if "--" in invocation else []
        prep = [*prep, *([*setting, *step] for step in internal[:-1])]
        call = _exec_runner([*narrowed, *forwarded], manager)
        return Way(folder, _sequence([*prep, call]), program="vitest", after=post)
    if run == command:
        return Way(folder, _sequence([*prep, _exec_runner(narrowed, manager)]), program="vitest")
    return None


def _exec_runner(command: list[str], manager: str) -> list[str]:
    words = _without_settings(command)
    if not words or words[0] in ("node", "bun", *_LAUNCHERS) or "/" in words[0]:
        return command
    prefix = ("npm", "exec", "--") if manager == "npm" else (manager, "exec")
    return [*command[: len(command) - len(words)], *prefix, *words]


def _sequence(steps: list[list[str]]) -> str:
    return " && ".join("CI=true " + " ".join(map(_quoted, terms)) for terms in steps)


def _compiled_test(path: str, folder: str, pattern: str, preparation: list[list[str]], files: Files) -> str:
    """The one emitted file that a recognized build maps into the final Node command."""
    source = path[len(folder) + 1 :] if folder else path
    targets = set()
    for command in preparation:
        if command and PurePosixPath(command[0]).name == "tsc":
            targets.add(_typescript_output(source, folder, files))
        elif (program := _node(command)[1]) and not _takes_files(command):
            targets.update(_copied_outputs(source, _in(folder, program), files))
    matches = {target for target in targets if target and Glob(pattern.removeprefix("./")).matches(target)}
    return matches.pop() if len(matches) == 1 else ""


def _typescript_output(path: str, folder: str, files: Files) -> str:
    """A file path that an explicit TypeScript output layout maps into an output directory."""
    try:
        data = json.loads(strip_jsonc("\n".join(files.lines(_in(folder, "tsconfig.json")))))
    except ValueError:
        return ""
    config = data.get("compilerOptions", {}) if isinstance(data, dict) else {}
    if not isinstance(config, dict) or config.get("noEmit") or config.get("emitDeclarationOnly"):
        return ""
    root, output = config.get("rootDir"), config.get("outDir")
    if not isinstance(root, str) or not isinstance(output, str):
        return ""
    source = PurePosixPath(path)
    within = PurePosixPath(root)
    extension = {".ts": ".js", ".tsx": ".jsx" if config.get("jsx") == "preserve" else ".js", ".mts": ".mjs", ".cts": ".cjs"}.get(
        source.suffix
    )
    if not extension or not source.is_relative_to(within):
        return ""
    return str((PurePosixPath(output) / source.relative_to(within)).with_suffix(extension))


def _copied_outputs(source: str, program: str, files: Files) -> set[str]:
    if not program.endswith((".js", ".mjs", ".cjs")) or not files.has(program):
        return set()
    root, language = _tree(program, "\n".join(files.lines(program)))
    copy = {
        _text(one.child_by_field_name("alias") or one.child_by_field_name("name"))
        for stmt in root.named_children
        if stmt.type == "import_statement" and string_value(stmt.child_by_field_name("source")) in ("node:fs", "fs")
        for one in walk(stmt, {"import_specifier"}, language)
        if _text(one.child_by_field_name("name")) == "copyFileSync"
    }
    targets = set()
    for stmt in root.named_children:
        call = as_call(stmt.named_child(0)) if stmt.type == "expression_statement" else None
        if call is not None and call.name in copy and len(call.args) >= 2:
            origin, target = map(string_value, call.args[:2])
            if origin is not None and posixpath.normpath(origin) == source and target:
                targets.add(posixpath.normpath(target))
    return targets


def _is_for_playwright(path: str, files: Files, others: OthersRead, *, by_name: bool) -> bool:
    """Whether what the file calls ``test``, ``it`` or ``expect`` is Playwright's; one of them is enough. *by_name*: the file imports something of
    Playwright itself. That says it, too, where a package brings them that is not read here, but not where one of them is a global, which
    Playwright has none of (https://playwright.dev/docs/writing-tests), or is of a program for unit tests."""
    from code_intel.review.ts_names import packages_behind  # review imports this module

    behind = packages_behind(path, "\n".join(files.lines(path)), ("test", "it", "expect"), others, files.leads)
    return "@playwright/test" in behind or (by_name and not behind & {"", *_UNIT_TESTS})


def _with_settings(path: str, files: Files) -> Way | None:
    """Playwright beside the settings that take the file. None where there are none, or nobody can read which files they take."""
    for folder in _folders(path):
        found = [said for name in sorted(files.beside(folder)) if (said := _SETTINGS.fullmatch(name))]
        for said in sorted(found, key=lambda one: one["other"] != ""):  # the one that Playwright finds by itself first
            dirs = _test_dirs(_in(folder, said[0]), files)
            if dirs is None:
                return None
            if any(f"{path}/".startswith(_below(folder, each)) for each in dirs):
                return Way(folder, _PLAYWRIGHT + (f" -c {shell_word(said[0])}" if said["other"] else ""), program="playwright")
    return None


def _below(folder: str, given: str) -> str:
    """How the path of what lies in the folder *given* begins, which is written from *folder*."""
    whole = posixpath.normpath(posixpath.join(folder, given))
    return "" if whole == "." else f"{whole}/"


def _test_dirs(settings: str, files: Files) -> list[str] | None:
    """Every ``testDir`` of the settings (https://playwright.dev/docs/api/class-testconfig#test-config-test-dir): their own folder where they name
    none, None where one is no plain text."""
    root, language = _tree(settings, "\n".join(files.lines(settings)))
    pairs = [(_text(n.child_by_field_name("key")).strip("'\""), n.child_by_field_name("value")) for n in walk(root, {"pair"}, language)]
    said = [value for key, value in pairs if key == "testDir"]
    short = any(_text(n) == "testDir" for n in walk(root, {"shorthand_property_identifier"}, language))
    dirs = [string_value(value) for value in said]
    if short or None in dirs:
        return None
    projects = [
        one for key, value in pairs if key == "projects" and value.type == "array" for one in value.named_children if one.type != "comment"
    ]
    by_project = [[value for value in said if one.start_byte <= value.start_byte < one.end_byte] for one in projects]
    is_left_out = sum(map(len, by_project)) == len(said) and [] in by_project  # one that says none takes the folder of the settings
    return [*(["."] if is_left_out or not dirs else []), *(each for each in dirs if each is not None)]


def _last_command(scripts: dict[str, str], name: str = "test", through: tuple[str, ...] = ()) -> list[str]:
    """The words of the command that gets what stands behind the script; [] where a shell would not read it either."""
    steps = _shell_steps(scripts[name])
    return _script_at(scripts, steps[-1], (*through, name)) if steps else []


def _shell_steps(script: str, *, only_sequence: bool = False) -> list[list[str]]:
    reader = shlex.shlex(script, posix=True, punctuation_chars=True)
    reader.whitespace_split = True
    try:
        words = [*reader]
    except ValueError:  # an open quote
        return []
    ends = [at for at, word in enumerate(words) if word and set(word) <= set("|&;()")]
    if only_sequence and (any(words[at] != "&&" for at in ends) or any("$" in word or chr(96) in word for word in words)):
        return []
    return [words[left + 1 : right] for left, right in zip([-1, *ends], [*ends, len(words)])]


def _script_at(scripts: dict[str, str], words: list[str], through: tuple[str, ...]) -> list[str]:
    called_with = _without_settings(words)
    if called_with and called_with[0] in _MANAGERS and not any(_ELSEWHERE.fullmatch(word) for word in called_with):
        called = [word for word in called_with[1:] if not word.startswith("-")]
        if called[:1] in (["run"], ["run-script"]):
            called = called[1:]
        elif called_with[0] == "bun":
            called = []  # ``bun test`` is a program of its own
        following = {"t": "test"}.get(called[0], called[0]) if called else ""
        if following in scripts and following not in through:
            return [*words[: len(words) - len(called_with)], *_last_command(scripts, following, through)]
    return words


def _without_settings(words: list[str]) -> list[str]:
    """The command without ``NODE_ENV=test`` before it."""
    return words[next((at for at, word in enumerate(words) if not re.match(r"\w+=", word)), len(words)) :]


def _takes_files(command: list[str]) -> str:
    """The program of :data:`_TAKES_FILES` that gets the names, "" where it is none of them."""
    words = _without_settings(command)
    if not words:
        return ""
    if PurePosixPath(words[0]).name in _LAUNCHERS:
        found = (at for at, word in enumerate(words) if at and any(PurePosixPath(word).name == name for name, _ in _TAKES_FILES))
        words = words[next(found, len(words)) :]
    if not words:
        return ""
    _, program = _node(words)
    if "node_modules" in PurePosixPath(program).parts:  # ``node node_modules/jest/bin/jest.js``
        return name if (name := PurePosixPath(program).stem, "") in _TAKES_FILES else ""
    given = words[1 : words.index(program)] if program in words[1:] else words[1:]
    return next((name for name, needs in _TAKES_FILES if PurePosixPath(words[0]).name == name and (not needs or needs in given)), "")


def _node(command: list[str]) -> tuple[str, str]:
    """Of a command that is node: all of it up to the file, and the file, "" for code (``-e``). Of another one nothing."""
    words = _without_settings(command)
    if not words or PurePosixPath(words[0]).name != "node":
        return "", ""
    before, rest = command[: len(command) - len(words) + 1], words[1:]
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        value = [rest.pop(0)] if option in (*_WITH_VALUE, *_CODE) and rest else []
        before += [] if option in _CODE else [option, *value]
    return " ".join(map(_quoted, before)), rest[0] if rest else ""


def _quoted(word: str) -> str:
    name, equals, value = word.partition("=")
    return f"{name}={shell_word(value)}" if equals and re.fullmatch(r"\w+", name) else shell_word(word)


def _imported(path: str, text: str) -> set[str]:
    """The modules that a file imports by name."""
    root, language = _tree(path, text)
    out = set[str | None]()
    for node in walk(root, {"import_statement", "call_expression"}, language):
        if node.type == "import_statement":
            out.add(string_value(node.child_by_field_name("source")))
        elif (call := as_call(node)) and call.name in ("require", "import") and call.args:
            out.add(string_value(call.args[0]))
    return {name for name in out if name}


def only_values(path: str, text: str) -> bool:
    """Data may refer to earlier data in this file. Imported values might be tests."""
    root, language = _tree(path, text)
    if root.has_error:
        return False
    names: set[str] = set()
    types: set[str] | None = None
    value = False
    pending = list(reversed(root.named_children))
    while pending:
        node = pending.pop()
        kind = node.type
        if kind in {"comment", "empty_statement", "interface_declaration", "type_alias_declaration"}:
            continue
        if kind == "import_statement":
            if not any(c.type == "import_clause" for c in node.named_children):
                return False
            if not any(c.type == "type" for c in node.children):
                if types is None:
                    types = {_text(n) for n in walk(root, {"type_identifier"}, language)}
                imported = {
                    _text(n)
                    for n in walk(node, {"identifier"}, language)
                    if not n.parent.child_by_field_name("alias") or n == n.parent.child_by_field_name("alias")
                }
                if not imported or not imported <= types:
                    return False
            continue
        if kind == "string" and node.parent.type == "expression_statement":
            continue  # A directive such as "use strict" supplies no data.
        if kind == "export_statement" and node.child_by_field_name("source"):
            return False
        if kind == "export_specifier":
            if _text(node.child_by_field_name("name")) not in names:
                return False
            continue
        if kind == "variable_declarator":
            name = node.child_by_field_name("name")
            if name.type != "identifier" or not _data(node.child_by_field_name("value"), names):
                return False
            names.add(_text(name))
        elif kind == "assignment_expression":
            left = _text(node.child_by_field_name("left"))
            if left != "module.exports" and not re.fullmatch(r"exports\.[$\w]+", left):
                return False
            pending.append(node.child_by_field_name("right"))
            continue
        elif kind in {"export_statement", "export_clause", "lexical_declaration", "variable_declaration", "expression_statement"}:
            pending.extend(reversed(node.named_children))
            continue
        elif not _data(node, names):
            return False
        value = True
    return value


def _data(node: Any, names: set[str]) -> bool:
    """Only literal values, local data names and containers built from them."""
    pending = [node]
    while pending:
        item = pending.pop()
        if item is None:
            return False
        if item.type in {"number", "true", "false", "null", "undefined", "comment"} or string_value(item) is not None:
            continue
        if item.type in {"identifier", "shorthand_property_identifier"} and _text(item) in names:
            continue
        if item.type in {"array", "object", "parenthesized_expression"}:
            pending.extend(item.named_children)
        elif item.type == "pair" and item.child_by_field_name("key").type != "computed_property_name":
            pending.append(item.child_by_field_name("value"))
        elif item.type in {"as_expression", "satisfies_expression"}:
            pending.append(next((c for c in item.named_children if c.type != "comment"), None))
        elif item.type == "unary_expression" and item.children[0].type == "-" and item.child_by_field_name("argument").type == "number":
            continue
        else:
            return False
    return True


def _tree(path: str, text: str) -> tuple[Any, Any]:
    language = language_of(PurePosixPath(as_text_says(path, text)).suffix)
    return Parser(language).parse(text.encode()).root_node, language


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _folders(path: str) -> list[str]:
    """The folders above the file, the nearest first; "" is the root."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[:size]) for size in range(len(parts), -1, -1)]


def _in(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _scripts(manifest: str, files: Files) -> dict[str, str]:
    try:
        read = json.loads("\n".join(files.lines(manifest)))
    except ValueError:
        return {}
    scripts = read.get("scripts") if isinstance(read, dict) else None
    return {name: script for name, script in scripts.items() if isinstance(script, str)} if isinstance(scripts, dict) else {}
