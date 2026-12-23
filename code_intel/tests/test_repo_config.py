"""The rules of .code-intel.toml, one per test, on parsed mappings (parse_config) and on files (load_repo_config).

test_workspace_config.py covers whole configs and the Workspace built from them.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from code_intel.repo_config import _SECTION_KEYS, ConfigError, load_repo_config, parse_config


def _parse(data: dict, tmp_path: Path, source: Path | None = None):
    return parse_config(data, tmp_path, tmp_path / "shop", source=source)


# -- unknown keys ------------------------------------------------------------------------------------------------


def test_unknown_keys_at_every_level_are_sorted_warnings(tmp_path):
    data = {"zeta": 1, "alpha": 2, "exclude": {"zz": 1, "aa": 2}, "repos": [{"path": "x", "flavour": 1, "colour": 2}]}
    assert _parse(data, tmp_path).warnings == (
        "unknown top-level key 'alpha' (ignored)",
        "unknown top-level key 'zeta' (ignored)",
        "[exclude]: unknown key 'aa' (ignored)",
        "[exclude]: unknown key 'zz' (ignored)",
        "[[repos]] #1: unknown key 'colour' (ignored)",
        "[[repos]] #1: unknown key 'flavour' (ignored)",
    )


def test_warnings_are_logged_with_their_source(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="code_intel.repo_config"):
        _parse({"zeta": 1}, tmp_path, source=tmp_path / "ci.toml")
        _parse({"alpha": 1}, tmp_path)
    assert [r.getMessage() for r in caplog.records] == [
        f"{tmp_path / 'ci.toml'}: unknown top-level key 'zeta' (ignored)",
        ".code-intel.toml: unknown top-level key 'alpha' (ignored)",
    ]


def test_warnings_are_logged_before_a_bad_list_raises(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="code_intel.repo_config"), pytest.raises(ConfigError):
        _parse({"zeta": 1, "exclude": {"patterns": [1]}}, tmp_path)
    assert "zeta" in caplog.text


# -- sections ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("section", sorted(_SECTION_KEYS))
@pytest.mark.parametrize("value", [["x"], [], "x", 0])
def test_a_section_must_be_a_table(tmp_path, section, value):
    with pytest.raises(ConfigError, match=rf"^\[{section}\] must be a table$"):
        _parse({section: value}, tmp_path)


def test_a_section_is_a_read_only_copy(tmp_path):
    table = {"roots": ["main"]}
    cfg = _parse({"dead_code": table}, tmp_path)
    table["roots"] = ["other"]
    assert cfg.section("dead_code") == {"roots": ["main"]}
    with pytest.raises(TypeError):
        cfg.section("dead_code")["roots"] = []  # type: ignore[index]
    with pytest.raises(TypeError):
        cfg.sections["mcp"] = {}  # type: ignore[index]
    assert cfg.section("frameworks") == {}


@pytest.mark.parametrize(
    ("section", "key", "field"),
    [
        ("exclude", "patterns", "exclude"),
        ("include", "patterns", "include"),
        ("languages", "enabled", "languages_enabled"),
        ("languages", "disabled", "languages_disabled"),
    ],
)
def test_pattern_and_language_lists_take_strings(tmp_path, section, key, field):
    assert getattr(_parse({section: {key: ["a", "b"]}}, tmp_path), field) == ("a", "b")
    assert getattr(_parse({section: {key: "a"}}, tmp_path), field) == ("a",)  # a lone string is a one-item list
    assert getattr(_parse({}, tmp_path), field) == ()
    for bad in (["a", 1], {"a": "b"}, 3):
        with pytest.raises(ConfigError, match=rf"^\[{section}\] {key} must be a list of strings$"):
            _parse({section: {key: bad}}, tmp_path)


def test_sections_are_checked_before_repos(tmp_path):
    with pytest.raises(ConfigError, match="must be a table"):
        _parse({"repos": [], "mcp": 3}, tmp_path)


# -- repos -------------------------------------------------------------------------------------------------------


def test_without_repos_the_start_folder_is_the_one_repo(tmp_path):
    for folder, name in [("My Repo!", "My-Repo-"), ("...", "repo"), (".hidden", "hidden")]:
        (repo,) = parse_config({}, tmp_path, tmp_path / folder).repos
        assert (repo.name, repo.path, repo.mount, repo.languages) == (name, (tmp_path / folder).resolve(), None, ("auto",))


@pytest.mark.parametrize("repos", [[], "x", {"path": "."}, 3])
def test_repos_must_be_a_non_empty_array(tmp_path, repos):
    with pytest.raises(ConfigError, match=r"^\[\[repos\]\] must be a non-empty array of tables$"):
        _parse({"repos": repos}, tmp_path)


def test_each_repo_must_be_a_table(tmp_path):
    with pytest.raises(ConfigError, match=r"^\[\[repos\]\] #2 must be a table$"):
        _parse({"repos": [{"path": "a"}, "b"]}, tmp_path)


@pytest.mark.parametrize("entry", [{}, {"path": ""}, {"path": 3}, {"name": "a"}])
def test_a_repo_needs_a_path(tmp_path, entry):
    with pytest.raises(ConfigError, match=r"^\[\[repos\]\] #1: 'path' is required$"):
        _parse({"repos": [entry]}, tmp_path)


@pytest.mark.parametrize(
    ("entry", "name"),
    [
        ({"path": "svc/api", "name": "orders"}, "orders"),
        ({"path": "svc/api"}, "api"),
        ({"path": "svc/api", "name": ""}, "api"),
        ({"path": "."}, "repo1"),
    ],
)
def test_a_repo_name_defaults_to_its_folder(tmp_path, entry, name):
    assert _parse({"repos": [entry]}, tmp_path).repos[0].name == name


@pytest.mark.parametrize("entry", [{"path": "x", "name": "a b"}, {"path": "x", "name": 5}, {"path": "my repo"}])
def test_a_repo_name_must_be_a_plain_word(tmp_path, entry):
    with pytest.raises(ConfigError, match=r"^\[\[repos\]\] #1: name .* must match "):
        _parse({"repos": [entry]}, tmp_path)


def test_a_bad_name_is_reported_before_a_bad_mount(tmp_path):
    with pytest.raises(ConfigError, match="name"):
        _parse({"repos": [{"path": "x", "name": "a b", "mount": 3}]}, tmp_path)
    with pytest.raises(ConfigError, match=r"^\[\[repos\]\] #1: 'mount' must be a string$"):
        _parse({"repos": [{"path": "x", "mount": 3}]}, tmp_path)


def test_a_repo_spec_reads_every_field(tmp_path):
    entry = {"path": "svc", "name": "api", "mount": "api/", "languages": ["python"], "role": 7, "display_name": "API"}
    (spec,) = _parse({"repos": [{**entry, "include": "src/", "exclude": ["gen/"]}]}, tmp_path).repos
    assert (spec.name, spec.path, spec.mount, spec.languages) == ("api", (tmp_path / "svc").resolve(), "api/", ("python",))
    assert (spec.role, spec.display_name, spec.include, spec.exclude) == ("7", "API", ("src/",), ("gen/",))


def test_a_repo_path_is_resolved_against_the_base(tmp_path):
    (spec,) = _parse({"repos": [{"path": "sub/../x"}]}, tmp_path).repos
    assert spec.path == (tmp_path / "x").resolve()


def test_role_and_display_name_are_text_and_default_to_empty(tmp_path):
    plain, numbered = _parse({"repos": [{"path": "a"}, {"path": "b", "role": 1, "display_name": 2}]}, tmp_path).repos
    assert (plain.role, plain.display_name, plain.include, plain.exclude) == ("", "", (), ())
    assert (numbered.role, numbered.display_name) == ("1", "2")


@pytest.mark.parametrize("languages", [None, []])
def test_a_repo_without_languages_detects_them(tmp_path, languages):
    entry = {"path": "x"} if languages is None else {"path": "x", "languages": languages}
    assert _parse({"repos": [entry]}, tmp_path).repos[0].languages == ("auto",)


@pytest.mark.parametrize("field", ["languages", "include", "exclude"])
def test_repo_lists_take_strings(tmp_path, field):
    with pytest.raises(ConfigError, match=rf"^\[\[repos\]\] #1 {field} must be a list of strings$"):
        _parse({"repos": [{"path": "x", field: [1]}]}, tmp_path)


def test_repo_names_must_be_unique(tmp_path):
    repos = [{"path": "a/x"}, {"path": "b/x"}, {"path": "c/y"}, {"path": "d/y"}, {"path": "e/z"}]
    with pytest.raises(ConfigError, match=r"^duplicate repo names: x, y$"):
        _parse({"repos": repos}, tmp_path)


# -- files -------------------------------------------------------------------------------------------------------


def test_a_toml_syntax_error_names_the_file(tmp_path):
    path = tmp_path / ".code-intel.toml"
    path.write_text("[[repos]\n")
    with pytest.raises(ConfigError, match=rf"^{path}: "):
        load_repo_config(tmp_path)


def test_a_loaded_config_names_its_file(tmp_path):
    found = tmp_path / ".code-intel.toml"
    found.write_text('[exclude]\npatterns = ["v/"]\n')
    assert load_repo_config(tmp_path).source == found
    explicit = tmp_path / "ci.toml"
    explicit.write_text("")
    assert load_repo_config(tmp_path, explicit).source == explicit


def test_a_file_that_is_not_utf8_is_a_config_error(tmp_path):
    path = tmp_path / ".code-intel.toml"
    path.write_bytes(b'[exclude]\npatterns = ["caf\xe9/"]\n')  # Latin-1: TOML files are UTF-8
    with pytest.raises(ConfigError, match=rf"^{path}: .*utf-8"):
        load_repo_config(tmp_path)


def test_the_framework_stage_falls_back_to_defaults_on_a_file_that_is_not_utf8(tmp_path, caplog):
    from pipeline.frameworks.stage import repo_sections

    (tmp_path / ".code-intel.toml").write_bytes(b"[dead_code]\nroots = ['\xff']\n")
    with caplog.at_level(logging.WARNING):
        assert repo_sections(tmp_path) == {}
    assert "using defaults" in caplog.text


def test_a_utf8_file_is_read_as_utf8(tmp_path):
    (tmp_path / ".code-intel.toml").write_bytes('[exclude]\npatterns = ["café/"]\n'.encode())
    assert load_repo_config(tmp_path).exclude == ("café/",)


def test_a_config_elsewhere_still_indexes_the_start_folder(tmp_path):
    start = tmp_path / "shop"
    start.mkdir()
    config = tmp_path / "conf" / "ci.toml"
    config.parent.mkdir()
    config.write_text('[exclude]\npatterns = ["v/"]\n')
    (repo,) = load_repo_config(start, config).repos
    assert (repo.name, repo.path) == ("shop", start.resolve())


def test_an_explicit_config_must_be_a_file(tmp_path):
    with pytest.raises(ConfigError, match=r"^config file not found: "):
        load_repo_config(tmp_path, tmp_path)


def test_without_a_file_the_start_folder_is_the_only_repo(tmp_path):
    cfg = load_repo_config(tmp_path)
    assert cfg.source is None and cfg.warnings == () and cfg.repos[0].path == tmp_path.resolve()


def test_cli_repos_resolve_against_the_working_folder(tmp_path, monkeypatch):
    (tmp_path / ".code-intel.toml").write_text('[[repos]]\npath = "x"\nflavour = 1\n')
    monkeypatch.chdir(tmp_path)
    cfg = load_repo_config(tmp_path, repos=[(None, Path("svc")), ("orders", Path("/abs/o"))], exclude=["gen/"])
    assert [(r.name, r.path) for r in cfg.repos] == [("svc", (tmp_path / "svc").resolve()), ("orders", Path("/abs/o"))]
    assert cfg.exclude == ("gen/",)
    assert cfg.warnings == ("[[repos]] #1: unknown key 'flavour' (ignored)",)  # the file's warnings stay
    assert [r.name for r in load_repo_config(tmp_path, repos=[(None, Path("one"))]).repos] == ["one"]
