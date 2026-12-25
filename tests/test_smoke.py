import tomllib
from pathlib import Path

import alpha_desk


def test_package_version_matches_pyproject() -> None:
    pyproject = Path(__file__).parent.parent / "pyproject.toml"
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    assert alpha_desk.__version__ == project["version"]
