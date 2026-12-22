# 0154. An update compares files with what the last build read, not with git's list of changes

**Status:** Accepted (`pipeline/file_state.py`, `pipeline/fingerprint.py`, `code_intel/freshness/refresh.py`). Replaces the
way [0041](0041-incremental-equals-full-on-every-stored-column.md) found the files to re-read.

## Context

An incremental build asked git which source files changed: a diff of the two commits, plus the files that differ from HEAD.
That list is not the list of files whose text a build would read differently. It left out, or named in a form the build
did not recognise:

- names git quotes (`café.py`, a name with a quote);
- a file renamed to another extension or into an excluded folder;
- a file that became a link or stopped being one, and the edited target of a link;
- a file git was told to skip (`--skip-worktree`), and a change of line endings only;
- an edit committed while the build ran.

In each case the update left old facts in the graph, and later updates kept them.

## Decision

- **A build records what it read of each source file** in the manifest (`read_files`): its stamp (inode, size, times) and a
  SHA-256 of its bytes, taken before the file is parsed. The next update lists the files as a full build does and re-reads
  each one whose digest differs. Listed and not recorded is added; recorded and not listed, or not on disk, is removed.
- **An unchanged stamp saves the read.** A file written within two seconds of being recorded gets no stamp, because a clock
  that ticks in seconds would hide a second write. Its digest is compared instead.
- **"Nothing changed" asks the same question** after the commit and the inputs match.
- **Git still gives** the list of tracked files, the commit, how far behind the graph is, and co-change history.
- A manifest without the record leads to one full build.

## Alternatives

- **Repair the git diff** case by case (`-z`, no rename detection, the mode changes). It needs a list that grows with each
  case, and git cannot report a link's target or a skipped file at all.
- **Stamps without a digest.** A fresh checkout gives every file a new stamp, so everything would be read as changed.

## Evidence

`test_update_sees_every_change.py`: each case compared with a full build of the same tree on every stored column; 13 of them
failed before. `test_file_state.py` holds the clock, link and unreadable-file cases.

## Consequences

- The manifest grows by one entry per source file.
- `BuildManifest.changed_since_build(path)` answers whether one file was edited after the build.
- Files that are not source code but decide links or roots (`pyproject.toml`, `go.mod`, `AGENTS.md`) are covered by
  [0153](0153-an-update-watches-the-other-files-a-stage-looks-for.md).
