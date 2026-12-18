"""Config-key facts: a changed line that reads a configuration key gets every other place the key lives.

Planted on a small synthetic package: a renamed env var still set in an example file and the docs, a dropped reader
of a key a config file still sets, two readers that disagree on a default, and a new read of a key a settings class
and a YAML file define. Controls that must stay silent: a line edited around an unchanged read, a read of an ordinary
object (not configuration), a key that is a common word across the repository, and a diff with no configuration.
"""

from __future__ import annotations

import pytest

from code_intel.review.config_keys import _common_words_out, check_config_keys, file_type, reads
from code_intel.review.engine import review

CLIENT = """import os


def timeout():
    return float(os.environ.get("SHOP_API_TIMEOUT", "30"))


def debug():
    return os.getenv("SHOP_DEBUG") == "1"


def owner(user):
    return user.get("email")
"""
SETTINGS = """class ShopSettings:
    region: str = "eu"
    retries: int = 3
"""
WORKER = """import os


def retries():
    return int(os.getenv("SHOP_RETRIES", "3"))
"""
ENV_EXAMPLE = "SHOP_API_TIMEOUT=30\nSHOP_DEBUG=0\nSHOP_RETRIES=3\n"
CONFIG_YAML = "shop:\n  region: eu\n  retries: 3\n"
DOCS = (
    "# Configuration\n\n- `SHOP_API_TIMEOUT`: seconds before a call to the API gives up.\n- `SHOP_DEBUG`: verbose logs.\n"
    "\nThe timeout is a number of seconds.\n"
)


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for path, text in {
        "shop/__init__.py": "",
        "shop/client.py": CLIENT,
        "shop/settings.py": SETTINGS,
        "shop/worker.py": WORKER,
        ".env.example": ENV_EXAMPLE,
        "config.yaml": CONFIG_YAML,
        "docs/config.md": DOCS,
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    return repo


def _edit(repo, path: str, old: str, new: str) -> list:
    text = (repo.path / path).read_text()
    assert old in text, old
    (repo.path / path).write_text(text.replace(old, new, 1))
    repo.commit(f"edit {path}")
    return review(repo.path, "HEAD~1..HEAD", checks=(check_config_keys,)).findings


def _sites(finding) -> set[str]:
    return {e.path for e in finding.evidence}


# ── the facts ─────────────────────────────────────────────────────────────────


def test_a_renamed_env_var_lists_where_the_old_name_is_still_set_and_documented(shop):
    (f,) = _edit(shop, "shop/client.py", '"SHOP_API_TIMEOUT", "30"', '"SHOP_TIMEOUT", "30"')
    assert f.rule == "config-key" and f.severity == "warning"
    assert f.facts["renamed_from"] == "SHOP_API_TIMEOUT" and f.facts["key"] == "SHOP_TIMEOUT"
    assert _sites(f) == {".env.example", "docs/config.md"}
    assert (f.path, f.side) == ("shop/client.py", "RIGHT")


def test_dropping_the_last_reader_of_a_key_a_config_file_still_sets_is_flagged(shop):
    (f,) = _edit(shop, "shop/client.py", 'os.getenv("SHOP_DEBUG") == "1"', "False")
    assert f.facts["key"] == "SHOP_DEBUG" and f.facts["dropped"] and f.side == "LEFT"
    assert _sites(f) == {".env.example", "docs/config.md"}


def test_two_readers_that_disagree_on_a_default_are_flagged_with_both_defaults(shop):
    findings = _edit(
        shop, "shop/client.py", "def owner(user):", 'def attempts():\n    return int(os.getenv("SHOP_RETRIES", "5"))\n\n\ndef owner(user):'
    )
    (f,) = findings
    assert f.severity == "warning" and f.facts["defaults"] == ['"5"', '"3"']
    assert "shop/worker.py" in _sites(f)


def test_a_new_read_lists_the_settings_class_and_the_config_file_that_define_it(shop):
    (f,) = _edit(shop, "shop/client.py", "def owner(user):", "def region(settings):\n    return settings.region\n\n\ndef owner(user):")
    assert f.severity == "info" and f.facts["key"] == "region"
    roles = {(e.path, e.note.split(" ")[0]) for e in f.evidence}
    assert ("shop/settings.py", "defined") in roles and ("config.yaml", "set") in roles


# ── silent controls ───────────────────────────────────────────────────────────


def test_a_line_edited_around_an_unchanged_read_says_nothing(shop):
    assert (
        _edit(
            shop,
            "shop/client.py",
            'return float(os.environ.get("SHOP_API_TIMEOUT", "30"))',
            'return int(os.environ.get("SHOP_API_TIMEOUT", "30"))',
        )
        == []
    )


def test_a_diff_without_configuration_says_nothing(shop):
    assert _edit(shop, "shop/client.py", 'return user.get("email")', 'return user.get("mail")') == []


def test_reads_only_configuration_receivers():
    assert [u.key for u in reads('x = os.environ["A_KEY"] or getenv("B_KEY", 1)')] == ["A_KEY", "B_KEY"]
    assert [(u.key, u.default) for u in reads('app.config.get("SECRET_KEY", "dev")')] == [("SECRET_KEY", '"dev"')]
    assert [u.key for u in reads("timeout = self.settings.request_timeout")] == ["request_timeout"]
    assert reads('user.get("email")') == [] and reads("settings.configure(x)") == []


def test_a_key_in_most_files_is_a_common_word_and_is_left_out():
    from code_intel.review.config_keys import Site

    common = {"id": [Site(f"m{i}.py", 1, "read", None, "") for i in range(30)], "SHOP_X": [Site("a.py", 1, "read", None, "")]}
    assert set(_common_words_out(common, files=100)) == {"SHOP_X"}


def test_which_files_are_searched_and_how():
    assert [
        file_type(p) for p in (".env.example", "deploy/prod.env", "Dockerfile", "app.yml", "setup.cfg", "README.md", "a.py", "logo.png")
    ] == ["env", "env", "docker", "yaml", "toml", "doc", "python", None]


def test_an_attribute_of_an_object_nothing_configures_is_not_a_key(shop):
    """`settings.parent` on a path named settings: no settings class or config file defines `parent`."""
    assert (
        _edit(shop, "shop/client.py", "def owner(user):", "def folder(settings):\n    return settings.parent\n\n\ndef owner(user):") == []
    )


def test_text_inside_strings_and_comments_is_not_read():
    assert reads('path = ".claude/settings.local.json"  # see config.example') == []
    assert [(u.key, u.attr) for u in reads("if settings.DEBUG:")] == [("DEBUG", True)]


def test_the_default_review_runs_the_check(shop):
    (shop.path / "shop/client.py").write_text(CLIENT.replace('"SHOP_API_TIMEOUT", "30"', '"SHOP_TIMEOUT", "30"'))
    shop.commit("rename the timeout variable")
    assert any(f.rule == "config-key" for f in review(shop.path, "HEAD~1..HEAD").findings)


def test_a_module_level_constant_in_a_settings_module_is_a_definition_and_comes_first(git_repo):
    repo = git_repo("site")
    repo.write("site/conf/global_settings.py", "SITE_CACHE_TTL = 300\n")
    repo.write("docs/cache.md", "Set `SITE_CACHE_TTL` to change how long pages stay cached.\n")
    repo.write("site/views.py", "def ttl(settings):\n    return 60\n")
    repo.commit("site")
    (repo.path / "site/views.py").write_text("def ttl(settings):\n    return settings.SITE_CACHE_TTL\n")
    repo.commit("read the cache ttl")
    (f,) = review(repo.path, "HEAD~1..HEAD", checks=(check_config_keys,)).findings
    assert [(e.path, e.note) for e in f.evidence] == [("site/conf/global_settings.py", "defined = 300"), ("docs/cache.md", "documented")]


def test_a_new_read_of_a_key_named_nowhere_else_says_nothing(shop):
    assert (
        _edit(shop, "shop/client.py", "def owner(user):", 'def zone():\n    return os.getenv("SHOP_ZONE_ONLY_HERE")\n\n\ndef owner(user):')
        == []
    )


def test_a_key_renamed_on_two_lines_is_one_finding(shop):
    text = CLIENT.replace(
        "def debug():", 'def timeout_ms():\n    return float(os.environ.get("SHOP_API_TIMEOUT", "30")) * 1000\n\n\ndef debug():'
    )
    (shop.path / "shop/client.py").write_text(text)
    shop.commit("a second reader")
    findings = _edit(
        shop,
        "shop/client.py",
        text,
        text.replace('"SHOP_API_TIMEOUT"', '"SHOP_TIMEOUT"').replace(
            'environ.get("SHOP_TIMEOUT", "30")) * 1000', 'environ.get("SHOP_TIMEOUT", "30")) * 1000'
        ),
    )
    assert [f.facts.get("renamed_from") for f in findings] == ["SHOP_API_TIMEOUT"]


# ── correctness: the same findings in every run, and an export is not a read ─────────────────────

_SEEDED = """
import json, sys
from pathlib import Path
from code_intel.review.config_keys import check_config_keys
from code_intel.review.engine import review
findings = review(Path(sys.argv[1]), "HEAD~1..HEAD", checks=(check_config_keys,)).findings
print(json.dumps(sorted([f.title, f.severity] for f in findings)))
"""


def test_the_findings_do_not_depend_on_the_hash_seed(shop):
    """One line reads REGION (the environment) and settings.region. Every spelling asked for must get the key's
    sites: filing them all under one spelling, picked by a set's order, made the findings change with PYTHONHASHSEED
    (seeds 0 and 3 disagreed)."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    import code_intel

    _edit(
        shop,
        "shop/client.py",
        "def owner(user):",
        'def zone(settings):\n    return os.environ.get("REGION") or settings.region\n\n\ndef owner(user):',
    )
    root = str(Path(code_intel.__file__).resolve().parents[1])  # this tree's code-intel
    runs = {
        seed: subprocess.run(
            [sys.executable, "-c", _SEEDED, str(shop.path)],
            env=os.environ | {"PYTHONHASHSEED": seed, "PYTHONPATH": root},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("0", "3")
    }
    assert runs["0"] == runs["3"] and "shop/settings.py" in runs["0"]  # the same finding, with the key's sites


def test_an_export_into_the_environment_is_a_set_not_a_read(shop):
    """``os.environ["SHOP_DEBUG"] = "1"`` hands a value to a child process: the changed line reads nothing."""
    assert _edit(shop, "shop/client.py", "def owner(user):", 'def spawn():\n    os.environ["SHOP_DEBUG"] = "1"\n\n\ndef owner(user):') == []
