# Contributing

Thank you for helping. This file says how a change gets in.

## Set up

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver
cd pyexchangeserver
uv sync
uv run pytest tests/eas tests/ews -q        # some areas; docs/testing.md has the layout
```

## The gate for every change

```bash
uv run ruff format --check .
uv run ruff check
uv run ty check
uv run pytest <the tests of the area you touched, and their neighbours>
```

The whole suite (`scripts/test_in_image.sh`, which runs `scripts/full_suite.sh` on the shipped Python; about three hours on two cores) runs before each release and in
CI on every pull request. The Microsoft Interop protocol suites (`.github/workflows/interop-*.yml`) run on
Windows runners for changes to EAS, EWS or the store: they are the acceptance gate for protocol behaviour.

## Rules that keep the project healthy

* **A behaviour change comes with its test.** If you change behaviour on purpose, change the tests that
  pinned the old one in the same pull request and say so in its description.
* **Never weaken a test to make it pass**: no skipping, `xfail`, loosened assertion or deleted test to get
  a green run. A strict `xfail` in `tests/security/` means a known weakness; fixing it means removing it
  from the list in `tests/security/conftest.py`.
* **Never edit `interop/` or a workflow's test-case list to get a suite green.** Fix the server.
* **No personal data**: examples and test data use `example.org`, `example.com`, `example.net`, `*.test`
  and the documentation address ranges. `tests/repo/` checks this, and that no file points at a document
  that is not in the repository.
* **Dependencies**: `uv add`, then `uv run python scripts/third_party.py --write` so `THIRD_PARTY.md` stays
  true; a new licence must fit MIT.
* Comments say *why*, in place. Keep lines at 100 characters (ruff enforces it).

## Pull requests

Small and focused is best: one change, its tests, a description of what and why. Draft pull requests are
welcome for discussion. By contributing you agree that your contribution is licensed under the MIT
licence of the project.
