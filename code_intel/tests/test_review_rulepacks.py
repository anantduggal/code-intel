"""Framework rule packs (code_intel/review/rulepacks.py): a framework's own documented rule, checked on the lines a
change adds, only in a repository that imports that framework. Each spec plants the breach and the code that keeps the
rule, which must stay silent.
"""

from __future__ import annotations

from code_intel.review.engine import review

PYPROJECT = '[project]\nname = "app"\nversion = "0"\n'


def _findings(git_repo, base: dict[str, str], head: dict[str, str], pyproject: str = PYPROJECT) -> list:
    repo = git_repo("packs")
    repo.write("pyproject.toml", pyproject)
    repo.write("app/__init__.py", "")
    for path, text in base.items():
        repo.write(path, text)
    repo.commit("base")
    for path, text in head.items():
        repo.write(path, text)
    repo.commit("change")
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "framework-rule"]


def _where(findings) -> set[tuple[str, int]]:
    return {(f.facts["pack"], f.line) for f in findings}


WORKFLOW = """from datetime import datetime

from temporalio import activity, workflow


@activity.defn
async def stamp() -> str:
    return datetime.now().isoformat()


@workflow.defn
class Order:
    @workflow.run
    async def run(self) -> str:
        return "ok"
"""


def test_a_clock_call_in_workflow_code_breaks_determinism(git_repo):
    head = WORKFLOW.replace('        return "ok"', "        started = datetime.now()\n        return str(started)")
    head = head.replace("    return datetime.now().isoformat()", "    return datetime.now().isoformat() + 'Z'")
    found = _findings(git_repo, {"app/flow.py": WORKFLOW}, {"app/flow.py": head})
    # the workflow's clock call; the activity's (also changed) is where such calls belong
    assert _where(found) == {("workflow-determinism", 15)}
    assert "workflow.now()" in found[0].suggestion and found[0].facts["source"].startswith("https://")


def test_the_same_code_without_the_framework_is_not_checked(git_repo):
    plain = WORKFLOW.replace("from temporalio import activity, workflow", "from app import activity, workflow")
    head = plain.replace('        return "ok"', "        started = datetime.now()\n        return str(started)")
    assert _findings(git_repo, {"app/flow.py": plain}, {"app/flow.py": head}) == []


API = """from fastapi import Depends, FastAPI

app = FastAPI()


def get_db():
    db = open_db()
    try:
        yield db
    finally:
        db.close()


def open_db():
    return object()


@app.get("/items")
def items(db=Depends(get_db)):
    return []
"""


def test_a_new_on_event_handler_and_a_yield_dependency_without_finally(git_repo):
    head = (
        API
        + """

@app.on_event("startup")
def warm():
    return None


def get_cache():
    cache = open_db()
    yield cache
    cache.close()


@app.get("/cached")
def cached(cache=Depends(get_cache)):
    return []
"""
    )
    found = _findings(git_repo, {"app/api.py": API}, {"app/api.py": head})
    # get_db keeps its cleanup in finally: silent
    assert _where(found) == {("lifespan-events", 23), ("yield-dependency-cleanup", 30)}


TASKS = """from celery import shared_task
from django.db import transaction


@shared_task
def notify(order_id):
    return order_id


def place(order):
    with transaction.atomic():
        order.save()
    notify.delay(order.id)
"""


def test_a_task_enqueued_inside_a_transaction(git_repo):
    head = (
        TASKS
        + """

def place_now(order):
    with transaction.atomic():
        order.save()
        notify.delay(order.id)


def place_on_commit(order):
    with transaction.atomic():
        order.save()
        transaction.on_commit(lambda: notify.delay(order.id))


def place_with(session, order):
    session.add(order)
    notify.apply_async((order.id,))
    session.commit()
"""
    )
    found = _findings(git_repo, {"app/tasks.py": TASKS}, {"app/tasks.py": head})
    # place enqueues after its block; place_on_commit defers to the commit hook
    assert _where(found) == {("enqueue-in-transaction", 19), ("enqueue-in-transaction", 30)}


MODELS = """from pydantic import BaseModel


class User(BaseModel):
    name: str
"""


def test_an_api_of_the_other_pydantic_major(git_repo):
    v1_style = (
        MODELS.replace("from pydantic import BaseModel", "from pydantic import BaseModel, validator")
        + """
    @validator("name")
    def strip(cls, v):
        return v.strip()
"""
    )
    v2_style = (
        MODELS.replace("from pydantic import BaseModel", "from pydantic import BaseModel, field_validator")
        + """
    @field_validator("name")
    def strip(cls, v):
        return v.strip()
"""
    )
    on_two = PYPROJECT + 'dependencies = ["pydantic>=2.5"]\n'
    on_one = PYPROJECT + 'dependencies = ["pydantic<2"]\n'
    assert _where(_findings(git_repo, {"app/m.py": MODELS}, {"app/m.py": v1_style}, on_two)) == {("pydantic-major", 7)}
    assert _where(_findings(git_repo, {"app/m.py": MODELS}, {"app/m.py": v2_style}, on_one)) == {("pydantic-major", 7)}
    # the version each repository declares: silent
    assert _findings(git_repo, {"app/m.py": MODELS}, {"app/m.py": v2_style}, on_two) == []
    assert _findings(git_repo, {"app/m.py": MODELS}, {"app/m.py": v1_style}, on_one) == []


DB = """from sqlalchemy.orm import sessionmaker

SessionLocal = sessionmaker()


def count():
    return 0
"""


def test_a_session_opened_and_never_closed(git_repo):
    head = (
        DB
        + """

def leaky():
    s = SessionLocal()
    return s.query(int).count()


def closed():
    s = SessionLocal()
    try:
        return s.query(int).count()
    finally:
        s.close()


def handed_on():
    s = SessionLocal()
    return s


def managed():
    with SessionLocal() as s:
        return s.query(int).count()
"""
    )
    found = _findings(git_repo, {"app/db.py": DB}, {"app/db.py": head})
    assert _where(found) == {("session-scope", 11)}


def test_every_rule_cites_the_frameworks_own_docs_and_has_a_check():
    from code_intel.review.libraries import RULE_PACKS
    from code_intel.review.rulepacks import _CHECKS

    assert RULE_PACKS and all(p.source.startswith("https://") and p.library and p.key in _CHECKS for p in RULE_PACKS)
