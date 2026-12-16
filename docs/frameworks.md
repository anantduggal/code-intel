# Frameworks, flags and API calls

## Entry points and alive roots

A function that a framework calls is alive even when no code in the repository calls it. The build recognizes:

| Framework | Recognized by | Becomes |
|---|---|---|
| FastAPI | `@router.get/post/put/delete/patch`, `@app.<method>` | an `Endpoint` node (`ROUTES_TO` the handler) |
| Temporal | `@workflow.defn`, `@activity.defn` | `Workflow` / `Activity` nodes |
| Ray Serve | `@serve.deployment`, `@serve.ingress` | a deployment node |
| Flask | `@<blueprint>.route(...)` | an alive root |
| click / typer | `@click.command`, `@<group>.command()`, `@<group>.group()`, `@<app>.command()` | an alive root (shown as an entry point in the generated docs) |
| Celery | `@app.task`, `@shared_task` | an alive root |
| signals | `@receiver`, `@connect`, `@on_event` | an alive root |
| pytest | `test_*` functions, `@pytest.fixture` | test roots |
| console scripts | `[project.scripts]` in `pyproject.toml`, `setup.cfg` entry points | alive roots |

Anything else that keeps code alive (a plug-in loader, a registry keyed by string) goes in the
[dead-code allowlist](configuration.md#dead-code-allowlist).

## Feature flags

When a frontend repository is given (`--frontend`), flag reads are detected in both stacks. A `FeatureFlag` node
`GATES` every symbol whose body reads it, `SAME_FLAG` links frontend and backend uses of one flag, and one-sided use
is marked on the node. Query with the `feature_flag` tool.

## API calls across the stack

Frontend `fetch` / `axios` calls are normalised to URL templates and linked to backend `Endpoint` nodes with
`CALLS_ENDPOINT`. Exact URLs get confidence 0.95, templated ones 0.60, and calls with no matching endpoint are
marked as orphans. Query with the `api_surface` tool; `impact` follows these edges, so a backend change lists its
frontend callers.
