"""mkdocs hooks: the design-decision index and nav are built from the records, so a record is one file.

Why: when the index table and the nav listed every record by hand, every change that added a record edited the same
two files (docs/decisions/index.md and mkdocs.yml) at the same lines. Records written in parallel then conflicted on
merge with one another, even though they shared nothing else. Now:
- the nav names only `decisions/index.md`, and `on_config` expands it into the index plus every record, in number
  order;
- `on_page_markdown` fills the index's table from each record's title and **Status:** line;
- when a newer record says, on its Status line, that it extends, refines or supersedes an older one, the older
  record's page gains a "Later records" line quoting that sentence, so nobody edits an older record to point forward;
- with the repository's whole history (the docs workflow checks it out in full), the index gains an "Accepted in"
  column, and an Accepted record whose Status line names no commit gains an "Accepted in" line: the first commit
  whose diff adds its Accepted Status line, read from git rather than written by hand.

Nothing here imports mkdocs, so the tests load this module without the docs toolchain.
"""

# No `from __future__ import annotations`: mkdocs and the tests load this file by path, and dataclasses with string
# annotations then look up a module that was never registered.
import functools
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

DECISIONS = "decisions"
INDEX = f"{DECISIONS}/index.md"
# In docs/decisions/index.md, the text between these lines (a note for readers on GitHub) becomes the table.
TABLE_START, TABLE_END = "<!-- decision-records -->", "<!-- /decision-records -->"
RECORD_NAME = re.compile(r"^(\d{4})-[\w.-]+\.md$")
TITLE = re.compile(r"^# (\d{4})\. (.+)$")
# A record may start with YAML front matter (MkDocs strips it from the page). The index does not read it: the title
# line and the Status line are the record's own words, and one source cannot drift from another.
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
# The Status paragraph, up to the next blank line: records wrap it at the line width, and a relation such as
# "Extends\n[0030](...)" must not be lost at the line break.
STATUS = re.compile(r"^\*\*Status:\*\*[ \t]*(.+?)(?=\n[ \t]*\n|\Z)", re.MULTILINE | re.DOTALL)
STATUS_WORDS = re.compile(r"\b(accepted|proposed|in progress|superseded|deprecated|rejected)\b", re.IGNORECASE)
# "Extends [0001](...)", "Refines [0006](...)", "Supersedes the on-disk format in [0002](...)": the verb, then the
# first linked record in the same sentence, with any records listed right after it ("Refines [0055](...) and
# [0056](...)"). A record named later in the sentence ("..., as [0003](...) did") is context, not a relation.
LINK = r"\[\d{4}\]\(\d{4}-[\w.-]+\.md\)"
RELATION = re.compile(r"\b(Extends|Refines|Supersedes)\b[^.]*?(" + LINK + r"(?:(?:,\s*|,?\s+and\s+)" + LINK + r")*)")
LINKED_NUMBER = re.compile(r"\[(\d{4})\]")
PAST = {"Extends": "Extended by", "Refines": "Refined by", "Supersedes": "Superseded by"}


@dataclass(frozen=True)
class Relation:
    verb: str  # Extends, Refines or Supersedes
    target: str  # the older record's number
    sentence: str  # the newer record's own sentence, quoted on the older record's page


@dataclass(frozen=True)
class Record:
    number: str
    name: str  # file name, e.g. 0013-generated-docs-regenerate-fully.md
    title: str
    status: str  # the Status line, without its label
    relations: tuple[Relation, ...] = field(default=())

    @property
    def status_words(self) -> str:
        """The status words in the order they appear: "Accepted", or "Accepted; Proposed" for a split decision.
        Supersession is shown as a relation, not here."""
        seen: list[str] = []
        for word in STATUS_WORDS.findall(self.status):
            word = word.capitalize()
            if word != "Superseded" and word not in seen:
                seen.append(word)
        return "; ".join(seen) or "-"


class RecordError(ValueError):
    """A record that the index cannot list: the message says which file and what to fix."""


def _sentences(text: str) -> list[str]:
    # A sentence ends at ". " outside backticks; good enough for one Status line.
    out, buf, in_code = [], [], False
    for i, ch in enumerate(text):
        buf.append(ch)
        if ch == "`":
            in_code = not in_code
        elif ch == "." and not in_code and (i + 1 == len(text) or text[i + 1] == " "):
            out.append("".join(buf).strip())
            buf = []
    if "".join(buf).strip():
        out.append("".join(buf).strip())
    return out


def parse_record(path: Path) -> Record:
    match = RECORD_NAME.match(path.name)
    if not match:
        raise RecordError(f"{path.name}: a record is named NNNN-slug.md")
    text = FRONT_MATTER.sub("", path.read_text(encoding="utf-8"), count=1)
    first = next((line for line in text.splitlines() if line.strip()), "")
    title = TITLE.match(first)
    if not title or title.group(1) != match.group(1):
        raise RecordError(
            f"{path.name}: the first line must be '# {match.group(1)}. <title>' (after the front matter, if any); "
            "the index reads the title and the **Status:** line, not front matter"
        )
    status = STATUS.search(text)
    if not status:
        raise RecordError(f"{path.name}: no '**Status:**' line")
    relations = []
    status_text = " ".join(status.group(1).split())
    for sentence in _sentences(status_text):
        for verb, links in RELATION.findall(sentence):
            relations += [Relation(verb, n, sentence) for n in LINKED_NUMBER.findall(links) if n != match.group(1)]
    return Record(match.group(1), path.name, title.group(2).strip(), status_text, tuple(relations))


def records(docs_dir: Path) -> list[Record]:
    folder = Path(docs_dir) / DECISIONS
    found = [parse_record(p) for p in sorted(folder.glob("[0-9][0-9][0-9][0-9]-*.md"))]
    numbers = [r.number for r in found]
    dupes = sorted({n for n in numbers if numbers.count(n) > 1})
    if dupes:
        raise RecordError(f"two records share a number: {', '.join(dupes)} (take the next number in your block)")
    return found


def later_records(found: list[Record]) -> dict[str, list[tuple[Record, Relation]]]:
    """Older record number -> the newer records that extend, refine or supersede it, in number order."""
    later: dict[str, list[tuple[Record, Relation]]] = {}
    for record in found:
        for relation in record.relations:
            later.setdefault(relation.target, []).append((record, relation))
    return later


def _cell(text: str) -> str:
    return text.replace("|", r"\|")


# A line that makes a record Accepted, as `git log -G` reads it (a POSIX basic regex).
ACCEPTED_LINE = r"^\*\*Status:\*\*.*Accepted"
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")


@functools.cache
def accepted_in(docs_dir: str) -> dict[str, str]:
    """For each record, by file name, the first commit whose diff adds an Accepted **Status:** line to it: the commit
    that brought the decision to this branch as Accepted. Empty without the whole history: in a shallow clone every
    record would seem to arrive in its one commit."""
    folder = Path(docs_dir).resolve() / DECISIONS
    root = folder.parent.parent

    def git(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True)

    if git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        return {}
    log = git("log", "--reverse", "--format=%x00%h", "--name-only", "-G", ACCEPTED_LINE, "--", os.path.relpath(folder, root))
    first: dict[str, str] = {}
    for chunk in log.stdout.split("\x00")[1:]:
        sha, *names = chunk.split()
        for name in names:
            first.setdefault(Path(name).name, sha)
    return first


def _accepted(record: Record) -> bool:
    return "Accepted" in record.status_words.split("; ")


def _commit_link(sha: str, repo_url: str) -> str:
    return f"[`{sha}`]({repo_url.rstrip('/')}/commit/{sha})" if repo_url else f"`{sha}`"


def index_table(found: list[Record], accepted: dict[str, str] | None = None, repo_url: str = "") -> str:
    """The index's table. With ``accepted`` (from :func:`accepted_in`), an "Accepted in" column names the commit each
    Accepted record arrived in."""
    by_number = {r.number: r for r in found}
    later = later_records(found)
    if accepted:
        rows = ["| # | Decision | Status | Accepted in | Related |", "|---|---|---|---|---|"]
    else:
        rows = ["| # | Decision | Status | Related |", "|---|---|---|---|"]
    for r in found:
        related = [
            f"{rel.verb} [{rel.target}]({by_number[rel.target].name})" for rel in r.relations if rel.target in by_number
        ]
        related += [f"{PAST[rel.verb]} [{newer.number}]({newer.name})" for newer, rel in later.get(r.number, [])]
        commit = ""
        if accepted is not None and _accepted(r) and r.name in accepted:
            commit = _commit_link(accepted[r.name], repo_url)
        cells = [f"[{r.number}]({r.name})", _cell(r.title), r.status_words]
        cells += [commit] if accepted else []
        rows.append("| " + " | ".join([*cells, "; ".join(related)]) + " |")
    return "\n".join(rows) + "\n"


def with_accepted_in(markdown: str, record: Record, accepted: dict[str, str], repo_url: str = "") -> str:
    """Add an "Accepted in" line under the Status line of an Accepted record that names no commit itself, so every
    accepted decision points at the change that carries it without anyone editing the record."""
    status = STATUS.search(markdown)
    if not status or not _accepted(record) or SHA.search(record.status) or record.name not in accepted:
        return markdown
    line = f"\n\n**Accepted in:** {_commit_link(accepted[record.name], repo_url)}"
    return markdown[: status.end()] + line + markdown[status.end() :]


def fill_index(markdown: str, found: list[Record], accepted: dict[str, str] | None = None, repo_url: str = "") -> str:
    start, end = markdown.find(TABLE_START), markdown.find(TABLE_END)
    if start < 0 or end < start:
        raise RecordError(f"{INDEX} lost its '{TABLE_START}' ... '{TABLE_END}' lines, where the table of records goes")
    return markdown[:start] + index_table(found, accepted, repo_url) + markdown[end + len(TABLE_END) :]


def with_later_records(markdown: str, record: Record, found: list[Record]) -> str:
    """Add a "Later records" line under the Status line of a record that newer records build on. A newer record the
    Status line already links (written by hand before this hook existed) is not repeated."""
    status = STATUS.search(markdown)
    entries = [
        f"[{newer.number}]({newer.name}): {rel.sentence}"
        for newer, rel in later_records(found).get(record.number, [])
        if f"]({newer.name})" not in (status.group(0) if status else "")
    ]
    if not status or not entries:
        return markdown
    line = "\n\n**Later records:** " + " ".join(entries)
    return markdown[: status.end()] + line + markdown[status.end() :]


def expand_nav(nav: list, found: list[Record]) -> list:
    """Replace the nav entry that names only the decisions index with a section: the index, then every record."""
    pages = [INDEX] + [f"{DECISIONS}/{r.name}" for r in found]
    out = []
    for item in nav:
        if isinstance(item, dict) and len(item) == 1:
            (title, value), = item.items()
            if value == INDEX:
                item = {title: pages}
            elif isinstance(value, list):
                item = {title: expand_nav(value, found)}
        out.append(item)
    return out


def _fail(error: RecordError):
    try:
        from mkdocs.exceptions import PluginError
    except ImportError:  # pragma: no cover - only without the docs toolchain
        raise error from None
    raise PluginError(str(error)) from None


# --- mkdocs hook entry points -----------------------------------------------------------------------------------


def on_config(config):
    try:
        config["nav"] = expand_nav(config["nav"] or [], records(Path(config["docs_dir"])))
    except RecordError as error:
        _fail(error)
    return config


def on_page_markdown(markdown, page, config, files):
    src = page.file.src_uri
    accepted, repo_url = accepted_in(str(config["docs_dir"])), config.get("repo_url") or ""
    if src == INDEX:
        try:
            return fill_index(markdown, records(Path(config["docs_dir"])), accepted, repo_url)
        except RecordError as error:
            _fail(error)
    if src.startswith(f"{DECISIONS}/") and RECORD_NAME.match(src.split("/", 1)[1]):
        found = records(Path(config["docs_dir"]))
        record = next(r for r in found if r.name == src.split("/", 1)[1])
        # Later records go under the Status line first, so "Accepted in" ends up directly beneath it.
        return with_accepted_in(with_later_records(markdown, record, found), record, accepted, repo_url)
    return markdown
