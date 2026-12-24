"""The planted-dead evaluator only plants public functions in applications."""

from pathlib import Path

import pytest

from eval.planted_dead import _public_api_mode, plant

pytestmark = pytest.mark.measuring

_LIBRARY = "[project]\nname = 'shop'\n"
_APP = _LIBRARY + "[project.scripts]\nshop = 'shop.cli:main'\n"


@pytest.mark.parametrize(
    ("config", "library"),
    [
        ("", False),
        (_LIBRARY, True),
        (_APP, False),
        (_LIBRARY + "[tool.code-intel.dead-code]\npublic-api = false\n", False),
        (_APP + "[tool.code-intel.dead-code]\npublic-api = true\n", True),
    ],
)
def test_plant_public_function_follows_root_policy(tmp_path: Path, config: str, library: bool) -> None:
    if config:
        (tmp_path / "pyproject.toml").write_text(config, encoding="utf-8")
    package = tmp_path / "shop"
    package.mkdir()
    for name in ("__init__.py", "a.py", "b.py"):
        (package / name).touch()

    assert _public_api_mode(tmp_path) is library
    planted = {symbol for symbol, _ in plant(tmp_path, {})}
    assert ("shop/a.py:planted_unused_report:Function" in planted) == (not library)
