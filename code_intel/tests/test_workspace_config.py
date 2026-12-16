"""Tests for .code-intel.toml loading (code_intel.repo_config) and the Workspace model (code_intel.workspace)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from code_intel.repo_config import ConfigError, legacy_frontend_config, load_repo_config
from code_intel.workspace import Workspace, normalize_mount


def _toml(root: Path, text: str) -> Path:
    p = root / ".code-intel.toml"
    p.write_text(text)
    return p


# ---------------------------------------------------------------------------
# repo_config
# ---------------------------------------------------------------------------


def test_no_config_is_one_repo_at_the_root(tmp_path: Path) -> None:
    shop = tmp_path / "shop"
    shop.mkdir()
    cfg = load_repo_config(shop)
    assert cfg.source is None and not cfg.legacy
    assert [(r.name, r.path, r.mount, r.languages) for r in cfg.repos] == [("shop", shop.resolve(), None, ("auto",))]
    ws = Workspace.from_config(cfg)
    assert ws.repos[0].mount == ""  # single-repo ids stay exactly as before


def test_repos_and_sections(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    _toml(
        tmp_path,
        """
        [[repos]]
        name = "api"
        path = "backend"
        languages = ["python"]
        role = "producer"

        [[repos]]
        name = "web"
        path = "frontend"
        exclude = ["dist/"]

        [exclude]
        patterns = ["vendor/", "*_pb2.py"]

        [dead_code]
        alive_decorators = ["@registry.register"]
        """.replace("\n        ", "\n"),
    )
    cfg = load_repo_config(tmp_path, exclude=["**/migrations/**"])
    assert [r.name for r in cfg.repos] == ["api", "web"]
    assert cfg.repos[0].path == (tmp_path / "backend").resolve() and cfg.repos[0].languages == ("python",)
    assert cfg.repos[1].exclude == ("dist/",) and cfg.repos[1].languages == ("auto",)
    assert cfg.exclude == ("vendor/", "*_pb2.py", "**/migrations/**")  # CLI patterns are appended
    assert cfg.section("dead_code")["alive_decorators"] == ["@registry.register"]
    assert cfg.section("coupling") == {}
    ws = Workspace.from_config(cfg)
    assert [(r.name, r.mount) for r in ws.repos] == [("api", "api/"), ("web", "web/")]


def test_unknown_keys_warn_but_load(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _toml(tmp_path, 'colour = "blue"\n[dead_code]\nalive = ["x"]\n[[repos]]\npath = "."\nflavour = 1\n')
    with caplog.at_level(logging.WARNING):
        cfg = load_repo_config(tmp_path)
    assert len(cfg.warnings) == 3
    assert any("colour" in w for w in cfg.warnings) and any("flavour" in w for w in cfg.warnings)
    assert "colour" in caplog.text


@pytest.mark.parametrize(
    "text, message",
    [
        ("[[repos]]\nname = 'a'\n", "'path' is required"),
        ("[[repos]]\nname = 'a b'\npath = '.'\n", "must match"),
        ("[[repos]]\nname = 'a'\npath = 'x'\n[[repos]]\nname = 'a'\npath = 'y'\n", "duplicate repo names"),
        ("[exclude]\npatterns = 'ok'\n[languages]\nenabled = [1]\n", "list of strings"),
        ("dead_code = 3\n", "must be a table"),
        ("[[repos]\n", "Expected"),  # TOML syntax error
    ],
)
def test_config_errors(tmp_path: Path, text: str, message: str) -> None:
    _toml(tmp_path, text)
    with pytest.raises(ConfigError, match=message):
        load_repo_config(tmp_path)


def test_explicit_config_path_and_cli_repos(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_repo_config(tmp_path, tmp_path / "missing.toml")
    cfg_file = tmp_path / "conf" / "ci.toml"
    cfg_file.parent.mkdir()
    (tmp_path / "conf" / "svc").mkdir()
    cfg_file.write_text("[[repos]]\nname = 'svc'\npath = 'svc'\n")
    cfg = load_repo_config(tmp_path, cfg_file)
    assert cfg.repos[0].path == (tmp_path / "conf" / "svc").resolve()  # relative to the config file
    cfg2 = load_repo_config(tmp_path, cfg_file, repos=[("orders", tmp_path), (None, tmp_path / "conf")])
    assert [r.name for r in cfg2.repos] == ["orders", "conf"]  # CLI repos replace the file's


def test_legacy_frontend_mapping(tmp_path: Path) -> None:
    be, fe = tmp_path / "be", tmp_path / "fe"
    (be / "frontend").mkdir(parents=True)  # a root-repo dir named like the mount is tolerated in legacy mode
    fe.mkdir()
    ws = Workspace.from_config(legacy_frontend_config(be, fe))
    assert [(r.name, r.mount) for r in ws.repos] == [("be", ""), ("fe", "frontend/")]
    assert ws.repo_of("frontend/js/cart.js:cart.js:File") == "fe"
    assert ws.repo_of("shop/orders.py:place_order:Function") == "be"
    assert ws.abs_path("frontend/js/cart.js") == fe.resolve() / "js/cart.js"


# ---------------------------------------------------------------------------
# workspace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw, want", [("", ""), (".", ""), ("/", ""), ("web", "web/"), ("web/", "web/"), ("a//b", "a/b/"), ("a\\b", "a/b/")])
def test_normalize_mount(raw: str, want: str) -> None:
    assert normalize_mount(raw) == want


@pytest.mark.parametrize("raw", ["/abs", "../up", "a/./b"])
def test_normalize_mount_rejects(raw: str) -> None:
    with pytest.raises(ConfigError):
        normalize_mount(raw)


def _ws(tmp_path: Path, repos: str) -> Workspace:
    _toml(tmp_path, repos)
    return Workspace.from_config(load_repo_config(tmp_path))


def test_mount_validation(tmp_path: Path) -> None:
    for d in ("a", "b", "c"):
        (tmp_path / d).mkdir()
    with pytest.raises(ConfigError, match="only one repo"):
        _ws(tmp_path, "[[repos]]\npath='a'\nmount=''\n[[repos]]\npath='b'\nmount=''\n")
    with pytest.raises(ConfigError, match="inside mount"):
        _ws(tmp_path, "[[repos]]\npath='a'\nmount='web/'\n[[repos]]\npath='b'\nmount='web/admin/'\n")
    (tmp_path / "a" / "web").mkdir()
    with pytest.raises(ConfigError, match="clashes"):
        _ws(tmp_path, "[[repos]]\npath='a'\nmount=''\n[[repos]]\npath='b'\nmount='web/'\n")
    with pytest.raises(ConfigError, match="not found"):
        _ws(tmp_path, "[[repos]]\npath='missing'\n")
    ws = _ws(tmp_path, "[[repos]]\npath='a'\nmount=''\n[[repos]]\nname='site'\npath='c'\n")
    assert [(r.name, r.mount) for r in ws.repos] == [("a", ""), ("site", "site/")]


def test_lookups_prefer_the_longest_mount(tmp_path: Path) -> None:
    for d in ("core", "web", "admin"):
        (tmp_path / d).mkdir()
    ws = _ws(tmp_path, "[[repos]]\npath='core'\nmount=''\n[[repos]]\npath='web'\nmount='web/'\n[[repos]]\npath='admin'\nmount='webadmin/'\n")
    assert ws.repo_of("web/cart.js") == "web"
    assert ws.repo_of("webadmin/x.ts") == "admin"
    assert ws.repo_of("webby.py") == "core"  # 'web/' needs the slash
    assert ws.graph_path("web", "js/cart.js") == "web/js/cart.js"
    assert ws.abs_path("webadmin/x.ts") == (tmp_path / "admin").resolve() / "x.ts"
    assert ws.names == ("core", "web", "admin")


def test_sidecar_round_trip(tmp_path: Path) -> None:
    for d in ("api", "web"):
        (tmp_path / d).mkdir()
    ws = _ws(tmp_path, "[[repos]]\npath='api'\nrole='producer'\n[[repos]]\npath='web'\ndisplay_name='Web shop'\n")
    out = tmp_path / ".code-intel"
    out.mkdir()
    assert Workspace.load_sidecar(out) is None  # graphs built before workspaces
    ws.save_sidecar(out)
    back = Workspace.load_sidecar(out)
    assert back is not None and back.to_dict() == ws.to_dict()
    assert back.repo_of("web/index.js") == "web"
