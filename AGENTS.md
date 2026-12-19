# Notes for coding agents

pyexchangeserver: an Exchange-protocol server (EAS 16.1, EWS, Autodiscover) with SMTP and a web UI, in
Python 3.12+, SQLite through SQLAlchemy. Code in `src/pyexchangeserver/` (layout: `docs/architecture.md`),
tests in `tests/` (layout: `tests/README.md`; running them: `docs/testing.md`).

* Use `uv` (`uv sync`, `uv run ...`). Before a commit: `uv run ruff format --check .`, `uv run ruff check`,
  `uv run ty check` and the tests the change touches plus their neighbouring files. The whole suite
  (`scripts/test_in_image.sh`, which runs `scripts/full_suite.sh` on the Python the server ships on) is long: run it before a release, not for every change.
* Read `CONTRIBUTING.md`: never weaken, skip or `xfail` a test to get green; never edit `interop/` or a
  workflow's test-case list; a deliberate behaviour change updates the tests that pinned the old one.
* The Microsoft Interop suites on Windows runners are the acceptance gate for protocol behaviour.
* No personal data and no pointers to documents outside the repository (`tests/repo/` enforces both).
* Judgement calls that someone may want to revisit go into `docs/decisions.md`.
* On a small machine, run heavy test runs one at a time; Hypothesis searches and the whole suite can use
  several gigabytes.
