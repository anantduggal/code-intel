from pathlib import Path

from click import types as click_types

from code_intel.tests.graph_fixture import build_python_graph, call_edge
from pipeline.frameworks.click_parameters import _CLICK_TYPES
from pipeline.invariants import check_invariants


def test_click_dispatches_to_the_parameter_type_converter(tmp_path: Path) -> None:
    source = """\
import click as cli
from click import option
from other import option as unrelated

class Input(cli.ParamType):
    def convert(self, value, param, ctx):
        return value

@cli.command()
@option("--input", type=Input())
def run(input):
    pass

@cli.command()
@unrelated("--input", type=Input())
def other(input):
    pass

@option("--input", type=Input())
def unregistered(input):
    pass
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    target = "app.py:Input.convert:Method"
    edge = call_edge(graph, "app.py:run:Function", target)
    assert edge is not None
    assert edge.metadata["call_line"] == 10
    assert call_edge(graph, "app.py:other:Function", target) is None
    assert call_edge(graph, "app.py:unregistered:Function", target) is None
    assert "calls_have_known_tier" not in {violation.check for violation in check_invariants(graph)}


def test_conversion_is_linked_when_click_is_in_the_graph(tmp_path: Path) -> None:
    click = """\
def command():
    pass

def option(*args, **kwargs):
    pass

class ParamType:
    def __call__(self, value, param, ctx):
        return self.convert(value, param, ctx)
"""
    source = """\
import click

def build():
    class Input(click.ParamType):
        def convert(self, value, param, ctx):
            return value

    @click.command()
    @click.option("--data", type=Input())
    def run(data):
        pass

    return run
"""
    graph = build_python_graph(tmp_path, {"click/__init__.py": click, "app.py": source})
    target = "app.py:build.Input.convert:Method"
    edge = call_edge(graph, "app.py:build.run:Function", target)
    assert edge is not None
    assert edge.metadata["call_line"] == 9


def test_click_converts_parameters_of_group_members(tmp_path: Path) -> None:
    source = """\
import click
from other import commands

class Input(click.ParamType):
    def convert(self, value, param, ctx):
        return value

@click.group()
def cli():
    pass

@cli.command()
@click.option("--input", type=Input())
def run(input):
    pass

@cli.group()
def sub():
    pass

@sub.group()
@click.option("--input", type=Input())
def nested(input):
    pass

@commands.command()
@click.option("--input", type=Input())
def unrelated(input):
    pass
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    target = "app.py:Input.convert:Method"
    assert call_edge(graph, "app.py:run:Function", target) is not None
    assert call_edge(graph, "app.py:nested:Function", target) is not None
    assert call_edge(graph, "app.py:unrelated:Function", target) is None


def test_click_registration_resolves_group_values_and_respects_shadowing(tmp_path: Path) -> None:
    groups = """\
import click

class CustomGroup(click.Group):
    pass

@click.command(cls=CustomGroup)
def customized():
    pass
"""
    app = """\
import click
from groups import customized

class Input(click.ParamType):
    def convert(self, value, param, ctx):
        return value

@click.group()
def cli():
    pass

alias = cli

@alias.command()
@click.option("--input", type=Input())
def aliased(input):
    pass

separate = click.Group()

@separate.command()
@click.option("--input", type=Input())
def constructed(input):
    pass

@customized.command()
@click.option("--input", type=Input())
def imported(input):
    pass

class OrdinaryCommand(click.Command):
    def command(self):
        return lambda callback: callback

@click.command(cls=OrdinaryCommand)
def plain():
    pass

@plain.command()
@click.option("--input", type=Input())
def ordinary(input):
    pass

def install(cli):
    @cli.command()
    @click.option("--input", type=Input())
    def shadowed(input):
        pass
"""
    graph = build_python_graph(tmp_path, {"groups.py": groups, "app.py": app})
    target = "app.py:Input.convert:Method"
    assert {
        source
        for source in ("aliased", "constructed", "imported", "install.shadowed", "ordinary")
        if call_edge(graph, f"app.py:{source}:Function", target) is not None
    } == {"aliased", "constructed", "imported"}


def test_click_group_decorator_accepts_an_external_group_class(tmp_path: Path) -> None:
    source = """\
import click
from outside import DYMGroup, Outside

class Input(click.ParamType):
    def convert(self, value, param, ctx):
        return value

@click.group(cls=DYMGroup)
def cli():
    pass

@cli.command()
@click.option("--input", type=Input())
def direct(input):
    pass

@cli.group(cls=DYMGroup)
def subgroup():
    pass

@subgroup.command()
@click.option("--input", type=Input())
def nested(input):
    pass

@click.command(cls=Outside)
def unknown():
    pass

@unknown.command()
@click.option("--input", type=Input())
def unrelated(input):
    pass
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    target = "app.py:Input.convert:Method"
    assert call_edge(graph, "app.py:direct:Function", target) is not None
    assert call_edge(graph, "app.py:nested:Function", target) is not None
    assert call_edge(graph, "app.py:unrelated:Function", target) is None


def test_registered_converters_follow_the_values_bound_when_click_reads_them(tmp_path: Path) -> None:
    types = """\
import click

class Number(click.Path):
    def convert(self, value, param, ctx):
        return value

class Text(click.Choice):
    def convert(self, value, param, ctx):
        return value

NUMBER = Number()
number_option = click.option("--number", type=NUMBER)
"""
    app = """\
import click
import types_
from types_ import Number, Text, NUMBER, number_option

LOCAL = Number()
option = click.option("--number", type=LOCAL)

@click.command()
@click.option("--number", type=LOCAL)
def same_file(number):
    pass

LOCAL = object()

@click.command()
@click.option("--number", type=LOCAL)
def rebound(number):
    pass

@click.command()
@click.option("--number", type=NUMBER)
def imported(number):
    pass

@click.command()
@click.option("--number", type=types_.NUMBER)
def through_module(number):
    pass

@click.command()
@option
def stored_option(number):
    pass

@click.command()
@number_option
def imported_option(number):
    pass

@click.command()
@click.option("--pair", type=click.Tuple([NUMBER, Text(["x"])]))
def paired(pair):
    pass
"""
    graph = build_python_graph(tmp_path, {"app.py": app, "types_.py": types})
    target = "types_.py:Number.convert:Method"
    names = ("same_file", "rebound", "imported", "through_module", "stored_option", "imported_option", "paired")
    assert {name for name in names if call_edge(graph, f"app.py:{name}:Function", target) is not None} == set(names) - {"rebound"}
    assert call_edge(graph, "app.py:paired:Function", "types_.py:Text.convert:Method") is not None


def test_click_converter_on_a_flask_group_alias(tmp_path: Path) -> None:
    source = """\
import click
from flask import Flask

app = Flask(__name__)
cli = app.cli

class Input(click.ParamType):
    def convert(self, value, param, ctx):
        return value

@cli.command()
@click.option("--value", type=Input())
def run(value):
    pass
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    assert call_edge(graph, "app.py:run:Function", "app.py:Input.convert:Method") is not None


def test_click_only_uses_converters_from_definite_assignments(tmp_path: Path) -> None:
    types = """\
import click

class A(click.ParamType):
    def convert(self, value, param, ctx):
        return "A"

class B(click.ParamType):
    def convert(self, value, param, ctx):
        return "B"

CHOICE = A()
OPTION = click.option("--value", type=A())
if flag:
    CHOICE = B()
    OPTION = click.option("--value", type=B())
"""
    source = """\
import click
import types_
from types_ import A, B, CHOICE, OPTION

@click.command()
@click.option("--value", type=CHOICE)
def imported(value):
    pass

@click.command()
@OPTION
def imported_option(value):
    pass

def make(flag):
    chosen = A()
    option = click.option("--value", type=A())
    if flag:
        chosen = B()
        option = click.option("--value", type=B())

    @click.command()
    @click.option("--value", type=chosen)
    def maybe(value):
        pass

    @click.command()
    @option
    def maybe_option(value):
        pass

    chosen = B()
    option = click.option("--value", type=B())

    @click.command()
    @click.option("--value", type=chosen)
    def reset(value):
        pass

    @click.command()
    @option
    def reset_option(value):
        pass
"""
    graph = build_python_graph(tmp_path, {"app.py": source, "types_.py": types})
    converters = [f"types_.py:{cls}.convert:Method" for cls in ("A", "B")]
    for name in ("imported", "imported_option", "make.maybe", "make.maybe_option"):
        assert all(call_edge(graph, f"app.py:{name}:Function", target) is None for target in converters)
    for name in ("make.reset", "make.reset_option"):
        assert call_edge(graph, f"app.py:{name}:Function", converters[0]) is None
        assert call_edge(graph, f"app.py:{name}:Function", converters[1]) is not None


def test_click_public_parameter_bases_dispatch_via_convert() -> None:
    assert _CLICK_TYPES == {
        name
        for name, cls in vars(click_types).items()
        if not name.startswith("_")
        and isinstance(cls, type)
        and issubclass(cls, click_types.ParamType)
        and cls.__call__ is click_types.ParamType.__call__
    }
