# 0073. Which parts of a Python repository are a library's public API

**Status:** Accepted. Extends [0070](0070-dead-code-oracle-design.md) and [0072](0072-dead-code-tiers.md).

## Context

A public name in a published library may have no caller in its own repository and still be used: other projects
import it. Dead code keeps such names alive (`alive_public_api`), and the labelled benchmark code-intel is measured on
(skylos-groundtruth) does the same: "an exported name of a package meant for other projects" is alive, while "code
inside an application (not a library) does not get this exemption".

Until now a repository was a library only at its root: packaging metadata there, with no console or GUI scripts (the
scripts make it an application, which is what Django's git-history oracle needs). Two cases on the DEV rounds
(py-2026-12 and py-2026-12-r2) did not fit:

- **A packaged subproject.** A research repository's root is an application, and one directory holds a library with
  its own `setup.py` (`src/open-r1-multimodal/`, which ships `open_r1` and a vendored COCO API). Four COCO methods
  labelled alive were confirmed dead.
- **A launched training script inside that library.** `open_r1/grpo_jsonl.py` is started by the repository's own
  `run_scripts/run_grpo_remember.sh` (`torchrun ... src/open_r1/grpo_jsonl.py`). Its reward functions are labelled
  dead. Treating every public name in the library as API made them alive.

## Decision

1. **Library directories.** The repository root, when it is a library, and each subproject directory that is one:
   a directory that holds `pyproject.toml`, `setup.py` or `setup.cfg` above Python files, declares no console or GUI
   scripts, and is not under `tests`, `examples`, `docs`, `tools`, `scripts` and the like, nor under a private
   (`_vendor`, `.cache`) or vendored (`vendor`, `third_party`) directory: a copy of another project is not this
   repository's API. `[tool.code-intel.dead-code]
   public-api = true | false` in the root `pyproject.toml` still decides for the whole repository.
2. **Public API.** Public names (no `_` component) in public modules of the packages under a library directory, with
   module paths taken from the deepest library directory (a leading `src` or `lib` that is not a package is dropped),
   and the public names a public package's `__init__` imports.
3. **A module the repository's own launchers run is a program, not API.** A tracked shell script, Makefile,
   Dockerfile, Procfile, justfile or YAML file whose command runs a script makes that module an entry point. Only
   the script a runner starts counts: the first argument of `python`, `torchrun`, `deepspeed` or `accelerate launch`
   that is neither an option nor an option's plain value (`8` in `--nproc_per_node 8`), when it is a `.py` path,
   with continuation lines joined and comments dropped. A later `.py` argument is the script's own, and `-m` / `-c`,
   apart or attached (`-mpytest`), run no script file. Matching errs toward
   keeping API status:
   - a path a command only mentions is not a launch: a linter's argument, a coverage setting, a `COPY` line;
   - `python -m pkg.mod` is not a launch: it is how a library module with a `__main__` block runs, and a dotted name
     cannot tell the repository's `http/server.py` from the standard library's `http.server`;
   - a path of one part names only a module beside its launcher; a longer path names every module whose path ends
     with it.

   Code: `pipeline/launchers.py`. At most 2,000 tracked launcher files, regular files of 256 KiB at most, are read.

## Alternatives

- **The root only** (before this change). The four COCO methods stay confirmed dead.
- **Every packaged directory is a library, scripts or not.** A subproject that declares console scripts is an
  application by the same rule as the root, so one rule answers both.
- **A module with an `if __name__ == "__main__":` block is a program.** 46 of rich's 78 library modules have such a
  block, for demos. Each would lose its API status. A launcher in the repository is a narrower signal of a program.
- **Any mention of a `.py` path, and `-m`, is a launch** (this rule's first version). A review found lint targets,
  coverage settings, `COPY` lines and `python -m http.server` turning library modules into programs, and a library
  module run with `-m` losing its API.
- **Count a launched module's names as dead whatever else holds.** A launched module can still export helpers that
  other modules import: those keep their callers and imports, as any symbol does. Rule 3 only withdraws the API
  exemption.

## Evidence

- Tests: `code_intel/tests/test_dead_code_public_api.py`. A subproject library, a subproject that declares scripts,
  packaging under `examples/`, private and vendored subprojects, and launched modules (`torchrun` across
  continuation lines, a Dockerfile `CMD`, a one-part path in another directory). Paths only mentioned (a linter, a
  coverage setting, `COPY`, a comment) and `-m` runs are not launches. Each test fails without its rule.
- DEV, definitions (labels as published). Before this change: P 0.71 (22/31), R 0.96, F1 0.815.
  - With rule 1 alone: P 0.79 (19/24), R 0.83, F1 0.809. The COCO false positives go; three reward functions of the
    launched script are lost.
  - With rules 1 to 3: P 0.82 (23/28), R 1.00, F1 0.902. This includes ADR 0071's rule 6, which adds one true
    positive.
- On the DEV repositories, rule 3 finds one launched module inside a library (`grpo_jsonl.py`). The others it finds
  are under `examples/` or `scripts/`, never API anyway.
- click 8.1.8, rich 13.9.4, flask 3.1.0 and Django 5.1.4: no status change from these rules.

## Consequences

- The five remaining DEV false positives are public names of a package that declares console scripts (VoxMel). The
  benchmark's rubric counts them as a library's API, and this rule calls the package an application, as Django's
  history needs. Which to follow is open.
- The launcher scan reads text files outside the graph, so a build reads more of the repository than its parsed
  languages. It is bounded, and it runs only when a library directory exists.
