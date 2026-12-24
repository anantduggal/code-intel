"""Other code that reads or writes the names a change reads or writes (``code_intel.review.data_sites``): the fields
part of the peers block (the block, its switch and the units: ``test_review_peers.py``).

A synthetic shop. ``Video`` declares ``status`` and ``thumbnail_url``; a background job (``shop/jobs.py``) fills both
and builds a payload with keys ``source`` and ``origin``; a gallery reads ``thumbnail_url``; a test reads the
``"state"`` key of ``show``'s answer. The change makes ``show`` read ``thumbnail_url`` and ``ping`` read the payload's
``"origin"``. Planted: the job's write and then the declaration of each name ``show`` now reads, ranked before the
gallery's read (the same way); the job's write of ``"origin"``. Negative controls: the change's own lines are never a
site; a name only a test reads ranks last; method calls, dunders, prose strings, attributes of modules from outside the
repository and keywords of their calls are not data; a name used everywhere is named, not listed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.review import data_sites as ds
from code_intel.review.engine import review
from code_intel.review.sources import Snapshot

MODELS = """from dataclasses import dataclass


@dataclass
class Video:
    id: int
    status: str = "new"
    thumbnail_url: str | None = None
"""
JOBS = """from shop.models import Video


def fill_thumbnail(video: Video, store) -> None:
    video.thumbnail_url = store.upload(video.id)
    video.status = "ready"


def enqueue() -> dict:
    return {"source": "job", "origin": "batch"}
"""
GALLERY = "def gallery(videos):\n    return [v.thumbnail_url for v in videos if v.thumbnail_url]\n"
API = """from shop.models import Video


def show(video: Video) -> dict:
    return {"id": video.id, "state": video.status}


def ping(payload: dict) -> str:
    return payload["source"]
"""
API_HEAD = API.replace('"state": video.status}', '"state": video.status, "thumb": video.thumbnail_url.lower()}').replace(
    'return payload["source"]', 'return payload["source"] or payload.get("origin")'
)
TEST = 'from shop.api import show\nfrom shop.models import Video\n\n\ndef test_show():\n    assert show(Video(id=1))["state"] == "new"\n'


def _line(text: str, fragment: str) -> int:
    return next(n for n, line in enumerate(text.splitlines(), 1) if fragment in line)


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    files = {
        "pyproject.toml": '[project]\nname = "shop"\nversion = "0.1"\n',
        "shop/__init__.py": "",
        "shop/models.py": MODELS,
        "shop/jobs.py": JOBS,
        "shop/gallery.py": GALLERY,
        "shop/api.py": API,
        "tests/test_api.py": TEST,
    }
    for path, text in files.items():
        repo.write(path, text)
    base = repo.commit("base")
    repo.write("shop/api.py", API_HEAD)
    return repo, base, repo.commit("head")


def _review(repo, base: str, head: str):
    return review(repo.path, f"{base}..{head}", cache_dir=None)


def test_a_name_the_change_now_reads_lists_its_writer_and_its_declaration_before_other_readers(shop):
    repo, base, head = shop
    sites = ds.find(_review(repo, base, head).context)
    assert sites.touched["thumbnail_url"].phrase() == "reads"
    where = [(u.path, u.line, u.role, u.scope) for u in sites.listed["thumbnail_url"]]
    assert where == [
        ("shop/jobs.py", _line(JOBS, "video.thumbnail_url ="), "write", "fill_thumbnail"),  # the writer the graph misses
        ("shop/models.py", _line(MODELS, "thumbnail_url:"), "declare", "Video"),
        ("shop/gallery.py", 2, "read", "gallery"),  # the same way as the change: last; one per line
    ]
    assert [u.path for u in sites.listed["origin"]] == ["shop/jobs.py"]
    own = {("shop/api.py", _line(API_HEAD, '"thumb"')), ("shop/api.py", _line(API_HEAD, '"origin"'))}
    assert not own & {(u.path, u.line) for uses in sites.listed.values() for u in uses}  # the change is not its own site
    # a name only a test uses the other way ranks after every name whose other way is in code
    assert list(sites.listed)[-1] == "state" and [u.path for u in sites.listed["state"]] == ["tests/test_api.py"]
    text, files = ds.part(_review(repo, base, head).context)
    assert "- `.thumbnail_url`, which the change reads (`shop/api.py:5`); elsewhere:\n" in text
    assert (
        f"  - shop/jobs.py:{_line(JOBS, 'video.thumbnail_url =')} in fill_thumbnail writes .thumbnail_url:  video.thumbnail_url = " in text
    )
    assert {"shop/models.py", "shop/jobs.py", "shop/gallery.py"} <= files


SOURCE = """import logging
import numpy as np
from sqlalchemy import Column
from shop.models import Video


class Order:
    total: int = 0
    note = Column(nullable=True)

    def __repr__(self):
        return self.__dict__


def work(o, row, cache, q):
    o.total += 1
    seen = o.status
    o.save()
    row["video_id"] = 1
    k = row["kind"]
    cache.get("hits")
    cache.setdefault("misses", 0)
    getattr(o, "owner")
    setattr(o, "owner", None)
    d = {"payload": 1}
    Video(status="new")
    q.filter(state="done")
    x = np.float32
    lvl = logging.INFO
    msg = row["a sentence, not a key"]
    return seen, k, d, x, lvl, msg
"""


def _snap(files: dict[str, str]) -> Snapshot:
    """A side of a review that is no commit: these files, and no repository to ask."""
    return Snapshot("", "", Path(), KnowledgeGraph(), list(files), _lines={path: text.splitlines() for path, text in files.items()})


def test_what_counts_as_reading_or_writing_a_name():
    snap = _snap({"m.py": SOURCE})
    got = {(u.name, u.form, u.role, u.line) for u in ds.uses_in(snap, "m.py", ds.internal_names(["shop/models.py", "m.py"]))}
    at = lambda fragment: _line(SOURCE, fragment)  # noqa: E731
    assert got == {
        ("total", "field", "declare", at("total: int")),
        ("note", "field", "declare", at("note =")),
        ("total", "attribute", "write", at("o.total +=")),
        ("status", "attribute", "read", at("o.status")),
        ("video_id", "key", "write", at('"video_id"')),
        ("kind", "key", "read", at('"kind"')),
        ("hits", "key", "read", at('"hits"')),
        ("misses", "key", "write", at('"misses"')),
        ("owner", "attribute", "read", at("getattr")),
        ("owner", "attribute", "write", at("setattr")),
        ("payload", "key", "write", at('"payload"')),
        ("status", "keyword", "write", at("Video(")),  # a repository class built with the field
        ("state", "keyword", "read", at("q.filter")),
    }  # not: o.save() (a call), __dict__, Column's nullable= and np / logging attributes (outside), the prose key


def test_a_name_used_everywhere_is_named_not_listed_and_the_section_keeps_to_its_caps(shop, monkeypatch):
    repo, base, head = shop
    monkeypatch.setattr(ds, "COMMON", 2)
    monkeypatch.setattr(ds, "MAX_NAMES", 1)
    sites = ds.find(_review(repo, base, head).context)
    assert {"id", "thumbnail_url"} <= set(sites.common) and "thumbnail_url" not in sites.listed
    text, _ = ds.part(_review(repo, base, head).context, sites)
    assert text.count("which the change") == 1  # one name block
    assert "more names with other uses: " in text and "Too common to list (over 2 other places each): `id`" in text


def test_a_removed_write_reads_as_no_longer_written(git_repo):
    repo = git_repo("shop")
    for path, text in {"shop/__init__.py": "", "shop/models.py": MODELS, "shop/jobs.py": JOBS, "shop/api.py": API}.items():
        repo.write(path, text)
    base = repo.commit("base")
    repo.write("shop/jobs.py", JOBS.replace('    video.status = "ready"\n', ""))
    sites = ds.find(review(repo.path, f"{base}..{repo.commit('head')}", cache_dir=None).context)
    assert sites.touched["status"].phrase() == "no longer writes"
    assert [(u.path, u.role) for u in sites.listed["status"]] == [("shop/api.py", "read"), ("shop/models.py", "declare")]


def test_without_git_the_snapshot_files_are_searched_by_word():
    snap = _snap({"a.py": "x = 1\nrow.status = 2\nstatuses = 3\n", "b.txt": "status\n", "c.py": "nothing\n"})
    assert ds._scan(snap, ["status"]) == {"a.py": {2}}
    assert ds._grep(snap, ["status"]) is None  # no repository: the caller scans


def test_the_repositorys_own_module_names_include_a_src_layout():
    assert ds.internal_names(["src/shop/api.py", "README.md"]) == frozenset({"src", "shop", "api"})


def _sites(found: ds.Sites) -> dict[str, list[tuple[str, int, str]]]:
    return {name: [(u.path, u.line, u.role) for u in uses] for name, uses in found.listed.items()}


def test_a_slow_clock_reads_the_same_files_and_lists_the_same_sites(shop, monkeypatch):
    repo, base, head = shop
    ctx = _review(repo, base, head).context
    plain = ds.find(ctx)
    now = [0.0]

    def slow() -> float:  # a loaded machine: every look at the clock, five seconds later
        now[0] += 5.0
        return now[0]

    monkeypatch.setattr(ds, "time", SimpleNamespace(monotonic=slow))  # this module's clock only
    slowed = ds.find(ctx)
    assert plain.candidates > 2 and slowed.read == plain.read == plain.candidates
    assert _sites(slowed) == _sites(plain) and slowed.common == plain.common and not slowed.guarded


def test_only_the_safety_guard_stops_the_reads_early_and_it_says_so(shop, monkeypatch, caplog):
    repo, base, head = shop
    ctx = _review(repo, base, head).context
    now = [0.0]

    def stuck() -> float:  # each file takes longer than the guard
        now[0] += ds.GUARD_SECONDS + 1
        return now[0]

    monkeypatch.setattr(ds, "time", SimpleNamespace(monotonic=stuck))
    with caplog.at_level("WARNING", logger=ds.__name__):
        found = ds.find(ctx)
    assert found.guarded and found.read < found.candidates and not found.complete
    assert "safety guard stopped the reads" in caplog.text
