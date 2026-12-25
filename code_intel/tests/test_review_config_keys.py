"""Config-key facts: a changed line that reads a configuration key gets every other place the key lives.

Planted on a small synthetic package: keys that lost their last reader while an example, a config file or the docs still name them, and a new read of
a key a settings class and a YAML file define. Controls that must stay silent: a key whose word is still in some code, a line edited around an
unchanged read, a read of an ordinary object (not configuration), a key that is a common word across the repository, and a diff with no configuration.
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


def test_dropping_the_last_reader_of_a_key_a_config_file_still_sets_is_flagged(shop):
    (f,) = _edit(shop, "shop/client.py", 'os.getenv("SHOP_DEBUG") == "1"', "False")
    assert f.facts["key"] == "SHOP_DEBUG" and f.facts["dropped"] and f.side == "LEFT"
    assert _sites(f) == {".env.example", "docs/config.md"}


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


def test_a_key_that_goes_from_two_lines_is_one_finding(shop):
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
    assert [f.facts["key"] for f in findings if f.facts.get("dropped")] == ["SHOP_API_TIMEOUT"]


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


# ── "no code reads it any more" ───────────────────────────────────────────────

NAMES = "DEBUG URL PORT HOST MODE WORKERS TLS_FILE ONLY_TESTED CART_SIZE".split()
#: By file before and after: what each line stands for is said beside it
STILL_READ = {
    "a.py": ("def a(cfg):\n    return cfg.keepalive\n", "def a(cfg):\n    return 2\n"),  # one of two readers, by an attribute
    "b.py": ("def b(cfg):\n    return cfg.keepalive or None\n",) * 2,
    "c.py": (
        "def c(config, tool):\n    return config['packages']\n",
        "def c(config, tool):\n    return tool['packages']\n",
    ),  # from another object
    "d.py": (  # two functions change places
        "def log(conf):\n    return conf.get('env_log_dir')\n\n\ndef tmp(conf):\n    return conf.get('env_tmp_dir')\n",
        "def tmp(conf):\n    return conf.get('env_tmp_dir')\n\n\ndef log(conf):\n    return conf.get('env_log_dir')\n",
    ),
    "e.py": ("def e(conf):\n    return 1\n", "def e(conf):\n    return conf.get('change_dir', str)\n"),  # a type, and no default
    "f.py": ("def f(conf):\n    return conf.get('change_dir', 'tests')\n",) * 2,
    "g.py": (
        "def g(config):\n    return config['task.title']\n",
        "def g(config):\n    return config['model.title']\n",
    ),  # the old name is carried over
    "h.py": ("MOVED = {}\n", "MOVED = {'task.title': 'model.title'}\n"),
    "i.py": ("import os\n\nWEB = os.environ['SHOP_URL'], os.environ['SHOP_PORT'], os.environ['SHOP_HOST']\n", "WEB = ()\n"),
    "m.py": (  # the names of its variables are put together
        "import os\n\nSIZE = os.environ['SHOP_CART_SIZE']\n\n\ndef cart(name):\n    return os.environ[f'SHOP_CART_{name}']\n",
        "import os\n\n\ndef cart(name):\n    return os.environ[f'SHOP_CART_{name}']\n",
    ),
    "n.py": ("import os\n\nWAIT = os.environ['TIMEOUT']\n", "WAIT = 3\n"),  # the docs have the word alone, and no variable
    "o.py": (  # a library puts them together, and takes any letters
        "import os\n\nWAIT = os.environ['MAIL_API_WAIT']\n",
        "class Mail(BaseSettings):\n    model_config = SettingsConfigDict(env_prefix='mail_')\n    api_wait: int = 3\n",
    ),
    "p.py": ("import os\n\nRATE = os.environ['BANK_RATE']\n", "if __name__ == '__main__':\n    main(auto_envvar_prefix=\"BANK\")\n"),
    "docs/wait.md": ("There is a timeout of 3 seconds.\n",) * 2,
    "web/env.ts": ("export const url = process.env.SHOP_URL;\n",) * 2,
    "entrypoint.sh": ('exec serve --port "$SHOP_PORT"\n',) * 2,
    "compose.yaml": (
        "services:\n  shop:\n    command: serve --host ${SHOP_HOST}\n    environment:\n      - SHOP_WORKERS=4\n      - SHOP_PORT=80\n",
    )
    * 2,
    "tests/test_i.py": ("import os\n\n\ndef test_i():\n    assert os.environ['SHOP_MODE'] == '1'\n", "def test_i():\n    assert True\n"),
    "conf.yaml": ("keepalive: 2\npackages: []\nenv_log_dir: log\nenv_tmp_dir: tmp\nchange_dir: x\ntask.title: y\n",) * 2,
}
LOST = {
    "j.py": (
        "import os\n\nLIMIT = os.environ['SHOP_WORKERS']\n",
        "def pool(make):\n    return make(shop_workers=2)\n",
    ),  # an argument is no variable
    "k.py": (
        "def k(settings):\n    return settings.SHOP_TLS_FILE\n",
        "def k(settings):\n    return settings.SHOP_GROUP\n",
    ),  # another takes its place
    "settings.py": ("class Settings:\n    SHOP_TLS_FILE: str = ''\n    SHOP_GROUP: str = ''\n",) * 2,
    "l.py": ("import os\n\nONLY = os.getenv('SHOP_ONLY_TESTED')\n", "ONLY = None\n"),  # a test keeps nothing alive
    "q.py": (
        "import os\n\nCERTIFICATE = os.environ['OIDC_FILE']\nWAYS = ['OIDC']\n",
        "WAYS = ['OIDC']\n",
    ),  # the word is another thing here
    "tests/test_l.py": ("def test_l(monkeypatch):\n    monkeypatch.setenv('SHOP_ONLY_TESTED', '1')\n",) * 2,
}


def test_a_key_is_lost_where_its_word_is_in_no_code_any_more(git_repo) -> None:
    repo = git_repo("lost")
    repo.write(".env.example", "".join(f"SHOP_{name}=1\n" for name in NAMES) + "MAIL_API_WAIT=1\nBANK_RATE=1\nOIDC_FILE=1\n")
    for side in (0, 1):
        for path, texts in {**STILL_READ, **LOST}.items():
            repo.write(path, texts[side])
        repo.commit(f"side {side}")
    findings = review(repo.path, "HEAD~1..HEAD", checks=(check_config_keys,)).findings
    told = {f.facts["key"]: (f.title.partition("`")[0], _sites(f)) for f in findings if f.severity != "info"}
    assert told == {
        "SHOP_WORKERS": ("No code reads ", {".env.example", "compose.yaml"}),
        "SHOP_TLS_FILE": ("No code reads ", {".env.example"}),
        "SHOP_ONLY_TESTED": ("No code reads ", {".env.example"}),
        "OIDC_FILE": ("No code reads ", {".env.example"}),
    }
