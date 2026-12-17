"""Every dx command has at least one test in the default (fast) run.

The default run skips tests marked slow, which start git, javac, javap or a shell. This test lists the
fast tests the way `pytest --collect-only` does and fails when a command has none, or when a command
is registered that this table does not know. A command that cannot do anything without a process
still needs a fast test of its logic with canned input (see tests/test_exact_canned.py and the
`fake_repo` tests of tests/test_history.py).
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

import dxit.commands

# command -> a regular expression that a fast test's id must match
FAST_TEST_OF = {
    "outline": r"test_cli\.py::.*outline",
    "slice": r"test_cli\.py::.*slice",
    "at": r"test_lookup\.py::.*_at",
    "where": r"test_lookup\.py::.*where",
    "def": r"test_symbols\.py::.*def",
    "refs": r"test_symbols\.py::.*refs",
    "index": r"test_symbols\.py::.*index",
    "deps": r"test_deps\.py::test_deps",
    "dependents": r"test_deps\.py::.*dependents",
    "callers": r"test_exact_canned\.py::.*callers",
    "implementers": r"test_exact_canned\.py::.*implementers",
    "commands": r"test_repo_facts\.py::.*commands",
    "modules": r"test_repo_facts\.py::.*modules",
    "history": r"test_history\.py::test_canned_history",
    "hotspots": r"test_history\.py::test_canned_hotspots",
    "export": r"test_share\.py::.*export",
    "import": r"test_share\.py::.*import",
    "repos": r"test_share\.py::.*repos",
    "link": r"test_xrepo\.py::test_link",
    "mcp": r"test_mcp\.py::test_mcp_call_equals_the_cli",
    "hooks": r"test_hooks\.py::test_cli_install_print_and_serve_without_config",
    "setup": r"test_setup\.py::test_cli_setup",
    "digest": r"test_outcomes\.py::test_digest",
    "affected": r"test_outcomes\.py::test_affected",
    "changed": r"test_outcomes\.py::test_changed",
    "stats": r"test_stats\.py::test_dx_stats",
    "map": r"test_map\.py::test_map",
    "insights": r"test_insights\.py::test_insights_is_a_lightweight_registered_command_not_an_mcp_tool",
    "impact": r"test_impact\.py::.*impact",
    "brief": r"test_impact\.py::.*brief",
}


def fast_test_ids() -> list[str]:
    root = Path(__file__).parent.parent
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=root, capture_output=True, text=True, encoding="utf-8",
    )  # the default addopts apply: slow tests are deselected
    return [line for line in done.stdout.splitlines() if "::" in line]


def test_every_registered_command_is_in_the_table():
    sub = argparse.ArgumentParser().add_subparsers()
    assert dxit.commands.register_all(sub) == []
    assert set(FAST_TEST_OF) == set(sub.choices) | {"outline", "slice"}


def test_every_command_has_a_fast_test():
    ids = fast_test_ids()
    assert len(ids) > 100, "collection failed"
    missing = [c for c, pattern in FAST_TEST_OF.items() if not any(re.search(pattern, i) for i in ids)]
    assert not missing, f"no fast test for: {missing}"
