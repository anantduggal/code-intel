"""The code-review engine: graph checks on both sides of a diff (``code-intel review``).

Entry points: :func:`code_intel.review.engine.review` (a :class:`~code_intel.review.model.Report`) and
:func:`code_intel.review.findings.attach` (the same findings as a section of the pull-request report of
:mod:`code_intel.pr`). See docs/review.md.
"""
