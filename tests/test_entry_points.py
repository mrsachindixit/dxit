"""The package installs the same CLI under two names: `dx` and `dxit`."""

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_dx_and_dxit_are_the_same_entry_point():
    scripts = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["dx"] == scripts["dxit"] == "dxit.cli:main"
