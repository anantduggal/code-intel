# 0118. Check Python await contracts and event-loop blocking at the call site

**Status:** Proposed for evaluation.

## Context

A change can preserve every parameter and still invalidate how an unchanged caller uses a result. Report a warning when a resolved call and its Python expression agree on the location. Distinguish passing a coroutine to another function from using it as a completed value. A synchronous wrapper can still return an awaitable.

## Decision

Before evaluating review quality, restrict the initial operation list to documented synchronous calls in four families. These are thread sleeps, direct local file operations, process launches that wait for completion, and synchronous HTTP requests. Use the standard library and the synchronous module-level request methods of the HTTP clients already in the shared library table. Exclude methods identified only by a short name, unknown clients, asynchronous APIs and process creation without a wait. Keep the exact names and public documentation sources in the shared library table in `code_intel/review/libraries.py`.

Only enable an entry for consumers. Resolve aliases from imports, account for local bindings, and exclude a package or module the checkout itself provides. The built-in file opener is implicit unless shadowed. Require an increase in the count of the operation in the changed body, an existing operation moved into async execution by conversion, or a new direct async call to an existing blocking helper. Follow resolved synchronous calls back to an async caller. Stop at opaque synchronous decorators and deferred execution boundaries.

## Alternatives

Searching the caller line for `await` misses the distinction between awaiting a receiver and awaiting a method on its result. Following every reference to a helper would also include passing the helper to a worker. Require a resolved invocation in an executing scope.

## Evidence

Run `uv run pytest -q code_intel/tests/test_review_async_contracts.py`. The public examples compare two commits in a temporary package. The first changes a price calculation into an async function and leaves two consumers in a separate file. The check cites the arithmetic use and the discarded coroutine. Other cases cover a caller still awaiting a synchronous value, new blocking operations, shadowed imports, worker boundaries and repositories that provide the imported library.

## Consequences

The graph can cite both ends of a call without executing reviewed code. It cannot prove that a branch runs or that a dynamic wrapper leaves the calling thread unchanged. A warning needs a reviewer to check those conditions. The two rules are one change for paired evaluation. Hold all other rules fixed, include the cost of both checks and judge the findings independently of their locations.
