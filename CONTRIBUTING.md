# Contributing

A useful contribution can be as small as telling us what happened when you accepted an
invitation. Did the organiser see your response? Did the event move on the Mac but stay put
on the phone? Those details help us find the part of the conversation that went wrong.

## Report a problem

Open a [GitHub issue](https://github.com/pyexchangeserver/pyexchangeserver/issues) with
the server version, client and OS versions, what you did, what you expected and what you
saw. For a documentation problem, include the page and the step where you got stuck.

**Keep your own mail private.** Recreate the problem with test accounts if you can.
Leave raw device captures, message bodies, identifiers, passwords and tokens out of issues.
[Report security problems privately](SECURITY.md).

## Set up

Install Python 3.12 or newer, Git and [uv](https://docs.astral.sh/uv/). For a first look
at the five browser apps, start the local server.

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
uv sync
uv run python scripts/web_dev_instance.py
```

Use the URL and disposable credentials in your terminal. Messages sent here go to a
local sink. Stop with Ctrl+C. To follow a request through the code, start with
[the architecture guide](docs/architecture.md) or the [web app guide](src/pyexchangeserver/web/apps/README.md).

## Test your change

Find the matching area in the [test directory](tests/README.md). Start with a test
that demonstrates the problem. For example, after changing app navigation, run

```bash
uv run pytest tests/web/test_shell.py tests/web/test_components.py
```

Run neighbouring tests as well. Before submitting a change, check the whole tree.

```bash
uv run ruff format --check .
uv run ruff check
uv run ty check
uv run pytest tests/repo
```

The [testing guide](docs/testing.md) explains device replays, the full release run and
which checks run in CI. Microsoft's Interop suites on Windows are the acceptance tests
for protocol behaviour.

## What reviewers look for

- **Keep changes focused.** Explain who benefits, what you changed and which checks you
  ran. If the old behaviour was deliberate, update its tests in the same pull request
  and explain why. A draft pull request is a good place to discuss a larger change.
- **Preserve the tests.** Don't skip a test, add an `xfail` or loosen an assertion to make a
  failure go away. For a known weakness in `tests/security/`, remove the strict `xfail` from
  `tests/security/conftest.py` when the fix lands. Leave `interop/` and the workflow case
  lists alone. Fix the server.
- **Use fictional data.** Choose `example.org`, `example.com`, `example.net`, `*.test` or the
  documentation IP ranges. [Repository checks](tests/repo/) catch signs of personal data
  and links to missing documents.
- **Explain choices where they matter.** Use comments to explain why, keep code lines to
  100 characters and record larger trade-offs in [Design decisions](docs/decisions.md).
- **Check licences.** Add dependencies with `uv add`. Check compatibility with MIT and
  run `uv run python scripts/third_party.py --write` to update [the dependency list](THIRD_PARTY.md).

By contributing, you agree to license your contribution under the project's [MIT licence](LICENSE).
