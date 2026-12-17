# 0117. Evaluate Java method liveness separately from classes and fields

**Status:** Proposed for evaluation. Extends [0060](0060-plugin-dead-code-roots.md). Preserves the production policy under [0012](0012-dead-code-roots-before-dead-code.md).

## Context

A Java method may be reached by a test runner, a dependency injection container, a service provider or reflection. Missing callers alone cannot distinguish these from unused private methods. Constructors, field initialization and class loading have different entry rules.

## Decision

Evaluate a method-only provider against independently compiled deletions. Apply [0060](0060-plugin-dead-code-roots.md) reasons for entry points, annotated methods, serialization hooks, constructors, method references and literal reflective lookups. Read provider class names from tracked service descriptors. Match public or protected members as potential API. Only enable methods in the repository's Java index. Leave type, field and initializer safeguards in place.

Resolve method references through the Java call index. When the receiver identifies several overloads, preserve those candidates without adding speculative call edges. For a receiver that cannot be resolved, keep the name within that repository. For reflective calls, inspect the string literal at the method-name position in the Java syntax tree. Only files with an indexed lookup call need this extra pass. Recompute roots when rerunning the provider.

## Alternatives

Allowing every method in an annotated class hides unused helpers. Checking individual method annotations narrows that effect. Treating a method reference as a call to every method with the same name would also keep unrelated classes alive. Use the receiver information already available in the call index.

## Evidence

Run `uv run pytest -q code_intel/tests/test_java_dead_roots.py code_intel/tests/test_java_method_references.py`. The suite explicitly invokes the provider and checks that a service factory, a method reference, a reflected method and annotated entry points survive while unused private and package methods remain eligible. The receiver and repository tests distinguish namesakes in different classes and separate mounts. The command test checks tracked files and the declaration line of each overload.

## Consequences

Run `uv run python -m eval.dead.polyglot.java_methods --repo ./shop` on a local Git checkout to obtain
candidate file, line and name triples. This command uses its own graph and rules under `eval/dead/polyglot/`.
Ordinary builds do not load this provider.
Check each proposed removal with clean javac and JUnit controls before treating it as safe.
An empty natural report leaves precision undefined.

A literal name can still match several overloads or a different class. Computed names, custom annotations
and service registration outside tracked files require further checks.
