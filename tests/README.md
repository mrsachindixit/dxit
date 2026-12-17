# tests/

Tests of `dx` (this folder and `fixtures/`) and of the benchmark's offline check (`test_hr1.py`).
For people who change the tool or the benchmark. Fast suite: `uv run pytest -q`; full suite: `uv run pytest -q -m "slow or not slow"`.
Do not change `fixtures/` casually: some tests compare against exact printed output.
