"""Settings that a change moves to another file: who asks for one before that file is read finds nothing, and the model has to hear of it."""

import re

import pytest

from code_intel.review import flows
from code_intel.review.ways import moved_settings

CONFIG = "core:\n  options:\n    home_dir:\n      default: a\nworker:\n  options:\n    pool_size:\n      default: 4\n    queue:\n      default: b\n    umask:\n      default: c\n"
STAYS = "core:\n  options:\n    home_dir:\n      default: a\n"
PACKAGE = "name: worker\n"
MOVED = "name: worker\nconfig:\n  worker:\n    options:\n      pool_size:\n        default: 4\n      queue:\n        default: b\n      umask:\n        default: c\n"
CONF = "def read(path): ...\n\n\nclass Conf:\n    def get(self, section, key, fallback=None): ...\n\n\nconf = Conf()\nread('config.yml')\n"
#: It asks for a setting that stays in capitals: the reader of this project's settings takes any letters.
HOME = "from conf import conf\n\nHOME = conf.get('core', 'HOME_DIR')\n"
RUN = """\
from conf import conf


class Worker:
    def __init__(self, pool):
        self.size = conf.get("worker", "POOL_SIZE")
        self.queue = conf.get("worker", "queue")
        self.umask = conf.get("worker", "umask", fallback=0)
        if conf.has("worker", "umask"):
            self.umask = conf.get("worker", "umask")
        self.pool = pool.get("queue")
        self.names = ["worker", "queue"]
        self.other = conf.get("core", "queue")
"""


@pytest.fixture
def leads(git_repo):
    """What the model is told of settings that moved, for a change of *old* to *new*: the text of each lead, with its places in their order."""

    def of(old: dict[str, str], new: dict[str, str]) -> list[tuple[str, list[tuple[str, int]]]]:
        repo = git_repo("shop")
        for state in (old, new):
            for path, text in state.items():
                repo.write(path, text)
            repo.commit("a change")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
            found = flows.question(report, change).first.leads
        return [(lead.what, lead.places) for lead in found if "moved from" in lead.what]

    return of


OLD = {"app/config.yml": CONFIG, "worker/package.yaml": PACKAGE, "conf.py": CONF, "home.py": HOME, "worker/run.py": RUN}
NEW = {"app/config.yml": STAYS, "worker/package.yaml": MOVED}


def test_settings_that_move_are_one_lead_with_those_first_that_have_no_other_value(leads):
    [(what, places)] = leads(OLD, NEW)
    assert places == [("worker/run.py", n) for n in (6, 7, 9, 10, 8)]
    assert (
        "`worker` moved from `app/config.yml` to `worker/package.yaml`" in what
        and "5 lines of code" in what
        and "the first 2 without" in what
    )
    assert "`POOL_SIZE` in the code is `pool_size` in the file" in what


def test_settings_that_go_to_a_file_for_each_place_are_one_lead(leads):
    [(what, places)] = leads(OLD, {"app/config.yml": STAYS, "at/here.yml": MOVED, "on/there.yml": MOVED})
    assert "to `at/here.yml`, `on/there.yml`, and 5 lines" in what and "is one of these files read" in what and len(places) == 5


def test_each_file_of_settings_is_read_once_on_each_side(leads, monkeypatch):
    read, real = [], moved_settings._in_blocks
    monkeypatch.setattr(moved_settings, "_in_blocks", lambda lines: read.append(lines) or real(lines))
    packages = {f"packages/p{n}/package.json": f'{{"name": "p{n}", "version": "1.0"}}\n' for n in range(6)}
    assert leads(packages, {path: text.replace("1.0", "1.1") for path, text in packages.items()}) == [] and len(read) == 2 * len(packages)


def test_a_file_that_can_be_read_no_more_has_moved_nothing(leads):
    assert leads(OLD, {"app/config.yml": "{{ settings }}: {{\n" + CONFIG, "worker/package.yaml": MOVED}) == []


#: Files whose aliases lead back into them, or to each other many times over, and one of lists in lists, for which YAML's own reader has no room.
ALIASES = {
    "one anchor under two sections": (
        "worker: &w {pool_size: 4}\nscheduler: *w",
        {("worker",), ("worker", "pool_size"), ("scheduler",), ("scheduler", "pool_size")},
    ),
    "an alias of a text, as a name and as a value": (
        "name: &pool pool_size\nworker: {*pool : 4, queue: *pool}",
        {("name",), ("worker",), ("worker", "pool_size"), ("worker", "queue")},
    ),
    "an anchor given twice": ("a: &x {one: 1}\nb: &x {two: 2}", None),
    "a mapping as a name, and an alias into it": (
        "a: &a {? &in {deep: 1} : {no: 1}, b: 1}\nc: *a\nd: *in",
        {("a",), ("a", "b"), ("c",), ("c", "b"), ("d",), ("d", "deep")},
    ),
    "a list that holds itself": ("a: &a [*a, {b: 1}]", {("a",), ("a", "b")}),
    "a mapping that holds itself": ("a: &a {b: *a, c: 1}", {("a",), ("a", "b"), ("a", "c")}),
    "a key that holds itself": ("a: &a {? *a : 1, c: 1}", {("a",), ("a", "c")}),
    "lists that hold the one before ten times": (
        "\n".join(f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 10) if i else '{b: 1}'}]" for i in range(11)),
        {chain for i in range(11) for chain in ((f"a{i}",), (f"a{i}", "b"))},
    ),
    "mappings that hold the one before ten times": (
        "\n".join(f"a{i}: &a{i} {{{', '.join(f'k{j}: *a{i - 1}' for j in range(10)) if i else 'b: 1'}}}" for i in range(11)),
        None,
    ),
    "an alias without an anchor": ("worker: {queue: *nowhere}", None),
    "lists in lists, deeper than any settings": ("a: " + "[" * 100_000 + "]" * 100_000, None),
}


@pytest.mark.parametrize(("text", "settings"), ALIASES.values(), ids=ALIASES)
def test_the_settings_of_a_file_with_aliases_have_an_end(text, settings):
    assert moved_settings._in_blocks(text.split("\n")) == settings


def test_other_letters_count_only_where_the_project_takes_any(leads):
    [(_, places)] = leads(OLD | {"home.py": HOME.replace("HOME_DIR", "home_dir")}, NEW)
    assert ("worker/run.py", 6) not in places and ("worker/run.py", 7) in places


def test_a_name_in_other_letters_that_is_a_setting_of_its_own_is_no_asker(leads):
    both = "worker_too:\n  options:\n    POOL_SIZE:\n      default: 1\n"
    [(_, places)] = leads(OLD | {"app/config.yml": CONFIG + both}, NEW | {"app/config.yml": STAYS + both})
    assert ("worker/run.py", 6) not in places and ("worker/run.py", 7) in places


#: How a line asks, in each language: it has nothing beside it to fall back on (0), asks first (1), has another value (2), or writes (-).
WAYS_TO_ASK = {
    "run.py": """\
from conf import conf, read

if conf.get("worker", "queue") == "b":  # 0
    print(conf.get("worker", "umask"))  # 0
SIZE = conf["worker"]["pool_size"] or 4  # 2
QUEUE = conf["worker"]["queue"]  # 0
UMASK = conf.get("worker", "umask") if conf.has("worker", "umask") else 0  # 1
SIZE = conf.getint("worker", "pool_size", suppress_warnings=True)  # 0
SIZE = conf.getint("worker", "pool_size", fallback=4)  # 2
SIZE = read(conf, "worker", "pool_size")  # 0
conf["worker"]["pool_size"] = 4  # -
conf["worker"]["pool_size"] += 4  # 0
conf.set("worker", "pool_size", "4")  # -
SIZE = conf["worker"].get("pool_size", 4)  # 2
try:
    SIZE = conf["worker"]["pool_size"]  # 0
except KeyError:
    SIZE = 4
""",
    "run.ts": """\
declare const conf: any;
export const a = conf.get<number>("worker.pool_size");  // 0
export const b = conf.get("worker.pool_size", { infer: true });  // 0
export const c = conf.get("worker.pool_size", 4);  // 2
export const d = (conf.get("worker.pool_size") as number) ?? 4;  // 2
conf["worker"]["pool_size"] = 4;  // -
export const e = conf["worker"]!["pool_size"]!;  // 0
export const f = (conf["worker"] as any)["pool_size"];  // 0
""",
    "run.go": """\
package main

func run() {
	a := viper.GetInt("worker.pool_size")                       // 0
	err := viper.UnmarshalKey("worker.pool_size", &a)           // 0
	b := cfg.Section("worker").Key("pool_size").MustInt(4)      // 2
	viper.SetDefault("worker.queue", "b")                       // -
	c := viper.GetString("worker.queue")                        // 2
	conf["worker"]["pool_size"] = 4                             // -
}
""",
    "run.rs": """\
fn run(c: &Config) -> Result<(), E> {
    let a = c.get_int("worker.pool_size")?; // 0
    let b = c.get::<i64>("worker.pool_size").unwrap(); // 0
    let d = c.get_int("worker.pool_size").unwrap_or(4); // 2
    let e = c["worker"]["pool_size"].as_i64().unwrap_or_default(); // 2
    let f = c["worker"]["pool_size"].as_str().unwrap().parse().unwrap_or(4); // 0
    if let Ok(g) = c.get_int("worker.pool_size") {} // 1
    let h = c.get_table("worker")?.get("pool_size").unwrap(); // 0
    Ok(())
}
""",
}


@pytest.mark.parametrize("path", WAYS_TO_ASK)
def test_those_come_first_that_fail(leads, path):
    text = WAYS_TO_ASK[path]
    [(what, places)] = leads(OLD | {"worker/run.py": "", path: text}, NEW)
    how = {n: line[-1] for n, line in enumerate(text.split("\n"), 1) if re.search(r"(#|//) [012]$", line)}
    assert places == [(path, n) for n in sorted(how, key=lambda n: (how[n], n))], what
    assert f"the first {list(how.values()).count('0')} without a value beside them" in what


def test_two_names_of_files_in_one_module_are_no_reader_of_both(leads):
    assert len(leads(OLD | {"conf.py": CONF + "\nONE = 'config.yml'\nTWO = 'package.yaml'\n"}, NEW)) == 1


#: The code shows that one reader has both files, or every asker has a value of its own.
QUIET = {
    "a third file gives them all": (OLD | {"defaults.ini": "[worker]\npool_size = 1\nqueue = a\numask = b\n"}, NEW),
    "one line at the top names both files": (OLD | {"conf.py": CONF + "\nFILES = ['config.yml', 'worker/package.yaml']\n"}, NEW),
    "one function names both files": (OLD | {"conf.py": CONF + "\n\ndef load():\n    read('config.yml')\n    read('worker/package.yaml')\n"}, NEW),
    "one function reads the folder that holds both": (
        OLD | {"app/config.yml": CONFIG, "conf.py": CONF + "\n\ndef load(root):\n    for path in root.glob('app/*.yml'):\n        read(path)\n"},
        {"app/config.yml": STAYS, "app/worker.yml": MOVED},
    ),
    "each asker has another value": (OLD | {"worker/run.py": "from conf import conf\n\nUMASK = conf.get('worker', 'umask', fallback=0)\n"}, NEW),
    "nobody asks by the section": (OLD | {"worker/run.py": "from conf import conf\n\nQUEUE = conf.get('queue', 'pool_size')\n"}, NEW),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new"), QUIET.values(), ids=QUIET)
def test_nothing_is_asked_where_it_is_answered(leads, old, new):
    assert leads(old, new) == []


INI = "[core]\nhome = a\n\n[worker]\npool_size = 4\n"
TOML = "[core]\nhome = 'a'\n\n[worker]\npool_size = 4\n"
JSON = '{\n  "core": {"home": "a"},\n  "worker": {\n    "pool_size": 4\n  }\n}\n'
#: The files of other kinds, and the ways to ask by the section and the name.
FORMS = {
    "ini, get of get": ("app.ini", INI, "[core]\nhome = a\n", "worker.ini", "[worker]\npool_size = 4\n", "run.py", "from conf import conf\n\nSIZE = conf.section('worker').get('pool_size')\n"),
    "toml, two indexes": ("app.toml", TOML, "[core]\nhome = 'a'\n", "worker.toml", "[worker]\npool_size = 4\n", "run.py", "from conf import conf\n\nSIZE = conf['worker']['pool_size']\n"),
    "json, typescript": ("app.json", JSON, '{\n  "core": {"home": "a"}\n}\n', "worker.json", '{\n  "worker": {\n    "pool_size": 4\n  }\n}\n', "run.ts", "declare const conf: any;\n\nexport const size = conf['worker']['pool_size'];\n"),
    "yaml, go, one text": ("app.yaml", "core:\n  home: a\nworker:\n  pool_size: 4\n", "core:\n  home: a\n", "worker.yaml", "worker:\n  pool_size: 4\n", "run.go", 'package main\n\nvar size = conf.GetInt("worker.pool_size")\n'),
}  # fmt: skip


@pytest.mark.parametrize(("was", "before", "after", "now", "text", "path", "use"), FORMS.values(), ids=FORMS)
def test_each_kind_of_file_and_way_to_ask(leads, was, before, after, now, text, path, use):
    [(_, places)] = leads({was: before, path: use}, {was: after, now: text})
    assert places == [(path, 3)]
