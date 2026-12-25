"""Python plug-ins without routes of their own: language conventions, task queues, CLIs, test runners, workflows."""

from __future__ import annotations

import re
from collections.abc import Mapping

from code_intel.constants import NodeKind
from pipeline.frameworks.base import AliveBase, AliveFunctions, BaseFrameworkPlugin
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index
from pipeline.languages.of_file import is_python


class PythonCorePlugin(BaseFrameworkPlugin):
    """What the language itself calls by convention (kept from the original alive patterns)."""

    id = "python-core"
    display_name = "Python conventions"
    packages = frozenset()
    alive_decorators = (
        ("alive_property", r"@property"),
        ("alive_signal", r"@(receiver|connect|signal_handler|on_event)"),
    )


class TemporalPlugin(BaseFrameworkPlugin):
    id = "temporal"
    display_name = "Temporal"
    packages = frozenset({"temporalio"})
    alive_decorators = (
        ("alive_framework", r"@workflow\.defn"),
        ("alive_framework", r"@activity\.defn"),
        ("alive_framework", r"@workflow\.(run|signal|query|update|init)\b"),
    )


class RayPlugin(BaseFrameworkPlugin):
    id = "ray"
    display_name = "Ray / Ray Serve"
    packages = frozenset({"ray"})
    alive_decorators = (
        ("alive_framework", r"@serve\.(deployment|ingress)"),
        ("alive_framework", r"@ray\.remote\b"),
    )


class TaskQueuePlugin(BaseFrameworkPlugin):
    """Celery (and Dramatiq, RQ, Huey): a registered task runs from a worker, never from a direct call."""

    id = "celery"
    display_name = "Celery / task queues"
    packages = frozenset({"celery", "dramatiq", "rq", "huey"})
    alive_decorators = (
        ("alive_celery", r"@(app\.task|shared_task|celery_app\.task)"),
        ("alive_celery", r"@\w+\.(task|periodic_task|actor)\b"),
        ("alive_celery", r"@(periodic_task|dramatiq\.actor|actor|job)\b"),
        ("alive_signal", r"@[\w.]+\.connect\b"),
    )
    alive_bases: Mapping[str, AliveBase] = {
        "Task": AliveBase("task class", frozenset({"run", "on_failure", "on_success", "on_retry", "after_return",
                                                   "before_start", "__call__"})),
    }


class MigrationsPlugin(BaseFrameworkPlugin):
    """Alembic revisions: the migration runner calls ``upgrade`` / ``downgrade`` (and env.py's run functions)."""

    id = "alembic"
    display_name = "Alembic"
    packages = frozenset({"alembic"})
    alive_functions = (
        AliveFunctions("migration step", names=frozenset({"upgrade", "downgrade"}), files=("*versions/*.py",)),
        AliveFunctions(
            "migration environment",
            names=frozenset({"run_migrations_online", "run_migrations_offline", "include_object", "include_name",
                             "process_revision_directives"}),
            files=("*env.py",),
        ),
    )


class ModelLibrariesPlugin(BaseFrameworkPlugin):
    """Pydantic, SQLAlchemy, Marshmallow and GraphQL libraries call decorated validators, listeners, resolvers."""

    id = "model-libraries"
    display_name = "Pydantic / SQLAlchemy / Marshmallow / GraphQL"
    packages = frozenset({"pydantic", "sqlalchemy", "sqlmodel", "marshmallow", "strawberry", "graphene"})
    alive_decorators = (
        ("alive_framework", r"@(pydantic\.)?(field_validator|model_validator|validator|root_validator"
                            r"|field_serializer|model_serializer|computed_field)\b"),
        ("alive_framework", r"@(orm\.)?(validates|reconstructor)\b"),
        ("alive_framework", r"@(sa\.|sqlalchemy\.)?event\.listens_for\b|@listens_for\b"),
        ("alive_framework", r"@(hybrid_property|hybrid_method)\b|@\w+\.(expression|comparator)\b"),
        ("alive_framework", r"@(marshmallow\.)?(pre_load|post_load|pre_dump|post_dump|validates_schema)\b"),
        ("alive_framework", r"@strawberry\.(type|input|interface|enum|field|mutation|subscription|federation\.\w+)\b"),
    )
    alive_bases: Mapping[str, AliveBase] = {
        "ObjectType": AliveBase("GraphQL type", frozenset({"mutate"}), prefixes=("resolve_",)),
        "Mutation": AliveBase("GraphQL mutation", frozenset({"mutate"}), prefixes=("resolve_",)),
    }


class CliPlugin(BaseFrameworkPlugin):
    """Click, Typer, argparse sub-commands and Fire: commands the CLI dispatches to."""

    id = "cli"
    display_name = "Click / Typer / argparse / Fire"
    packages = frozenset({"click", "typer", "argparse", "fire"})
    alive_decorators = (
        # @click.command/@click.group, commands registered on a group or app object (@cli.command(),
        # @orders.group(), typer's @app.command()), and a group's @cli.result_callback()
        ("alive_framework", r"@[\w.]+\.(command|group|result_callback)\b"),
        ("alive_framework", r"@\w+\.callback\s*\("),
    )
    # Each with the words that all of its matches hold: a search for those takes no time, one of the pattern goes through every place of a
    # file, and "fire" is in "firefox". The large files of one project took 2 of the 22 seconds of its dead-code pass.
    _REFS = (
        (b"typer.run(", re.compile(rb"\btyper\.run\(\s*([A-Za-z_]\w*)")),
        (b"fire.Fire(", re.compile(rb"\bfire\.Fire\(\s*([A-Za-z_]\w*)")),
        (b".add_command(", re.compile(rb"\.add_command\(\s*([A-Za-z_][\w.]*)")),
        (b".add_typer(", re.compile(rb"\.add_typer\(\s*([A-Za-z_][\w.]*)")),
        (b"set_defaults(", re.compile(rb"\bset_defaults\([^)]*?\b(?:func|handler|command)\s*=\s*([A-Za-z_][\w.]*)")),
        (b"app.command(", re.compile(rb"\bapp\.command\([^)]*\)\(\s*([A-Za-z_]\w*)")),
    )

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots = super().alive(ctx)
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            src = ctx.source(fp)
            if src is None or not any(k in src for k in (b"typer", b"fire", b"add_command", b"set_defaults", b"add_typer")):
                continue
            for words, rx in self._REFS:
                for m in rx.finditer(src) if words in src else ():
                    ref = m.group(1).decode()
                    node = idx.resolve(fp, ref)
                    if node is not None and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT):
                        roots.setdefault(node.id, f"alive_framework: cli: dispatched by the CLI ({ref})")
        return roots


_UNITTEST_METHODS = frozenset({
    "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpTestData", "asyncSetUp", "asyncTearDown",
    "run", "debug", "shortDescription", "id",
})


class TestRunnerPlugin(BaseFrameworkPlugin):
    """pytest and unittest: tests, fixtures, hooks and set-up methods the runner calls."""

    id = "pytest"
    display_name = "pytest / unittest"
    packages = frozenset()  # tests are found by convention, whatever the runner
    alive_decorators = (
        ("alive_test", r"@pytest\.fixture"),
        ("alive_test", r"@(pytest\.)?hookimpl\b"),
        ("alive_test", r"@fixture\b"),
    )
    alive_bases: Mapping[str, AliveBase] = {
        b: AliveBase("test case", _UNITTEST_METHODS, prefixes=("test",))
        for b in ("TestCase", "IsolatedAsyncioTestCase", "SimpleTestCase", "TransactionTestCase",
                  "LiveServerTestCase", "StaticLiveServerTestCase", "APITestCase", "APISimpleTestCase",
                  "APITransactionTestCase", "AsyncTestCase", "AioHTTPTestCase")
    }
    alive_functions = (
        AliveFunctions("pytest hook", patterns=("pytest_*",)),
        AliveFunctions(
            "test module set-up",
            names=frozenset({"setup_module", "teardown_module", "setup_function", "teardown_function",
                             "setUpModule", "tearDownModule", "load_tests"}),
            files=("*test*.py", "*conftest.py"),
        ),
        AliveFunctions(
            "test class set-up",
            names=frozenset({"setup_method", "teardown_method", "setup_class", "teardown_class", "setup", "teardown"}),
            files=("*test*.py",),
            methods=True,
        ),
    )

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots = super().alive(ctx)
        for node in ctx.symbols():
            if not is_python(node):
                continue
            base = node.file_path.rsplit("/", 1)[-1]
            if not (base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"):
                continue
            bare = node.name.rsplit(".", 1)[-1]
            if node.kind == NodeKind.FUNCTION and bare.startswith("test"):
                roots.setdefault(node.id, "alive_test: pytest test function")
            elif node.kind == NodeKind.CLASS and bare.startswith("Test"):
                roots.setdefault(node.id, "alive_test: pytest test class")
                for m in ctx.members(node):
                    if m.name.rsplit(".", 1)[-1].startswith("test"):
                        roots.setdefault(m.id, "alive_test: pytest test method")
        return roots
