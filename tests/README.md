# The tests

One pytest suite, laid out by area. The layers, the areas, the device recordings, the opt-in switches and the
coverage figure are described in [docs/testing.md](../docs/testing.md).

| Directory | What it holds |
|---|---|
| `eas/`, `ews/`, `smtp/`, `mail/`, `calendaring/`, `timezones/`, `rules/`, `store/`, `sending/`, `server/` | Layer 1: the server's code, by area |
| `admin/`, `adminops/`, `setup/`, `rehearsal/`, `ops/` | The command line, the admin panel's back end, the first-run wizard and rehearsal, the deploy and backup tooling |
| `web/` | The web UI and its JavaScript |
| `security/`, `harness/`, `repo/` | One file per security finding; tests of the harness; guards on the repository |
| `device/` | Layer 3: real recordings, the replay harness and synthetic transcripts, device-shaped scenarios |
| `support/`, `fixtures/`, `schemas/` | Shared helpers, data files, Microsoft's XSDs |

```bash
uv run pytest tests/eas tests/ews     # some areas
scripts/test_in_image.sh              # the whole suite, with coverage, on the Python the server ships on (Docker)
scripts/full_suite.sh                 # the same on the host's own Python (run from a separate checkout)
```
