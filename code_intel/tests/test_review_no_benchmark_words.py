"""The review's product text names no benchmark: no evaluation repository, item id, benchmark word or calibration
claim tied to a set, in comments, docstrings, strings or prompt files. Code may still import or call any library: the
scan reads only text (``tokenize``), never names in code. Benchmark numbers belong in docs/decisions/ and eval/."""

from __future__ import annotations

import io
import re
import sys
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCOPES = ("code_intel/review", "code_intel/skills/review")
PROMPT_GLOBS = ("integrations/**/*review*", "integrations/**/*review*/**/*")
SUFFIXES = (".py", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".j2", ".jinja")
_SLUGS = r"pallets/click|pallets/flask|psf/requests|textualize/rich|encode/httpx|fastapi/fastapi|python-attrs/attrs"
RULES = {
    "an evaluation repository": re.compile(rf"\b(click|pallets|flask|fastapi|httpx|textualize|python-attrs)\b|{_SLUGS}", re.I),
    "a common-word repository named as a repository": re.compile(
        r"\b(on|in|of|from) (rich|requests|attrs)\b(?! (to|from|that|which|and|or|with|for|per)\b)|\b(rich|requests|attrs)'s?\b(?!-)|\b(rich|requests) \(",
        re.I,
    ),
    "an item id": re.compile(r"\bb7-[0-9a-f]{6,}|\b(click|rich|flask|requests|httpx|fastapi|attrs) [0-9a-f]{7,40}\b", re.I),
    "a benchmark word": re.compile(
        r"\bgold (bug|line|fix|set|item|file)s?\b|\b(DEV|TEST) (set|split)s?\b|catch@\d|\bnever20\b|(?i:\bMartian\b|\bGreptile\b)"
        r"|(?i:\bCodeRabbit\b)|\bSZZ\b|\bbug-introducing\b|\bbenchmarks?\b|\bclimb\b"
    ),
    "a calibration claim tied to a set (cite a record in docs/decisions/ instead)": re.compile(
        r"\b(measured|calibrated|tuned) on .{0,40}\b(commits|items|cases|PRs)\b", re.I
    ),
}


def _files() -> list[Path]:
    found = [p for scope in SCOPES for p in (ROOT / scope).rglob("*")] + [p for g in PROMPT_GLOBS for p in ROOT.glob(g)]
    return sorted({p for p in found if p.is_file() and p.suffix in SUFFIXES and "__pycache__" not in p.parts})


def _texts(path: Path) -> list[tuple[int, str]]:
    """(line, text) of what a reader reads: comments and string literals of Python, every line of anything else."""
    source = path.read_text(errors="replace")
    if path.suffix != ".py":
        return list(enumerate(source.splitlines(), 1))
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING) or tok.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
            out += [(tok.start[0] + k, line) for k, line in enumerate(tok.string.splitlines())]
    return out


#: The one module allowed to name libraries, as facts about them (an import name, a dotted call prefix); prose there
#: is checked like anywhere else, and so are item ids, benchmark words and calibration claims.
LIBRARY_FACTS = "code_intel/review/libraries.py"
_REPO_RULES = ("an evaluation repository", "a common-word repository named as a repository")
_DOTTED = re.compile(r"[A-Za-z_]\w*(\.\w+)*\.?")
_DOCS_URL = re.compile(r"https://\S+")  # one link: an entry's source, the library's public docs
_ITEM_URL = re.compile(r"/(issues|pull|pulls|commit|commits|compare|merge_requests)/")  # a link to an item, never docs


def _library_fact(path: Path, why: str, text: str) -> bool:
    """In the library-facts module, a repository-name hit on a string that is only an import name or a dotted prefix
    (``"httpx"``, ``"httpx."``, ``"httpx.Client"``), or only a link to the library's docs (its entry's source, never
    an issue, pull request or commit): a fact about a library, not a benchmark reference."""
    inner = text.strip().strip("\"'").strip()
    docs = bool(_DOCS_URL.fullmatch(inner)) and not _ITEM_URL.search(inner)
    return path.relative_to(ROOT).as_posix() == LIBRARY_FACTS and why in _REPO_RULES and (bool(_DOTTED.fullmatch(inner)) or docs)


def hits(path: Path) -> list[str]:
    return [
        f"{path.relative_to(ROOT)}:{n}: {why}: {m.group(0)!r}"
        for n, text in _texts(path)
        for why, rx in RULES.items()
        if (m := rx.search(text)) and not _library_fact(path, why, text)
    ]


def test_every_library_fact_cites_its_source():
    """Each entry of the library-facts module (when it exists) rests on the library's public docs, never an item."""
    if not (ROOT / LIBRARY_FACTS).exists():
        pytest.skip("no library-facts module yet")
    from code_intel.review import libraries  # pyright: ignore[reportAttributeAccessIssue]

    entries = list(libraries.LIBRARIES)
    assert entries and all(str(getattr(e, "source", "")).strip() for e in entries)


def test_only_library_names_and_prefixes_are_exempt_in_the_library_facts_module(tmp_path, monkeypatch):
    fake = tmp_path / "code_intel" / "review" / "libraries.py"
    fake.parent.mkdir(parents=True)
    fake.write_text(
        'PREFIX = "httpx."\nNAME = "flask"\nDOCS = "https://flask.example.org/en/stable/appcontext/"\n'
        'ITEM = "https://github.com/pallets/flask/issues/1"\nPROSE = "a Flask app context"\n# see b7-002c38d4c5\n'
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    found = hits(fake)
    found_rules = [h.split(": ")[1] for h in found]
    assert found_rules == ["an evaluation repository", "an evaluation repository", "an item id"]  # item link, prose, id


def test_the_scan_covers_the_review_prompts_and_not_this_file():
    files = {str(p.relative_to(ROOT)) for p in _files()}
    assert any(f.endswith("SKILL.md") and "review" in f for f in files)  # a prompt under a folder named for review
    assert not any("test_review_no_benchmark_words" in f for f in files)  # this file names what it forbids


@pytest.mark.parametrize(
    "text, flagged",
    [
        ("# 5 is click's p90", True),
        ("# measured on 30 merged commits of a repo", True),
        ('"""on rich it finds 82.2%"""', True),
        ("# see b7-002c38d4c5", True),
        ("# found by greptile", True),
        ("# the gold line of an item", True),
        ("# rich text in a terminal, HTTP requests, the attrs of a node", False),
        ("import click\nclick.echo('x')\n", False),
        ("# a calibration (docs/decisions/0033)", False),
    ],
)
def test_the_rules_flag_benchmark_text_and_pass_plain_words(tmp_path, text, flagged):
    p = tmp_path / "probe.py"
    p.write_text(text + "\n")
    assert any(rx.search(t) for _, t in _texts(p) for rx in RULES.values()) is flagged


def test_the_reviews_product_text_names_no_benchmark():
    found = [h for p in _files() for h in hits(p)]
    assert found == [], "\n".join(found)
