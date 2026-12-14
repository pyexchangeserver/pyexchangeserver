# Testing

Three layers test this server. Two live in this repository, in one pytest suite. The third runs on Windows,
against Microsoft's own tests.

| Layer | What it is | Where | How it runs |
|---|---|---|---|
| 1. Code | Unit and integration tests of the server's code, by area | `tests/<area>/` | `uv run pytest` |
| 2. Microsoft Interop | Microsoft's protocol conformance suites against a running server | `interop/`, `.github/workflows/interop-*.yml` | dispatched on `windows-latest` |
| 3. Devices | What Apple's clients send, replayed or imitated | `tests/device/` | `uv run pytest tests/device` |

Layer 2 is the acceptance gate for protocol work; layers 1 and 3 are the everyday checks. The suite holds about
27 000 tests.

## Layer 1: the code, by area

Every directory under `tests/` is an area of the server:

| Directory | What it covers |
|---|---|
| `eas/` | ActiveSync: WBXML, Sync, Ping, FolderSync, Provision, Search, ItemOperations, the EAS side of mail and PIM items |
| `ews/` | EWS operations, item and folder shapes, notifications, the EWS side of meetings |
| `smtp/` | SMTP in and out: submission, relay, DKIM / ARC / SRS / DMARC, greylisting, rspamd, limits, domains |
| `mail/` | Mail content on every surface: MIME, headers, TNEF, text conversion, threading |
| `calendaring/` | Meetings, iMIP in and out, recurrence and occurrences, free/busy, all-day dates, repeating tasks |
| `timezones/` | Zones and clocks: daylight saving, Windows zone ids and blobs, wall-clock arithmetic |
| `rules/` | Inbox rules and Out-of-Office |
| `store/` | The SQLite store: schema, migrations, the sync engine, the blob store and its backfill |
| `sending/` | The send path: what runs inside and outside the write lock, memory per message, large-send slots |
| `server/` | The HTTP front: Autodiscover, auth limits, body caps, access log, capture mode, TLS reload, shutdown |
| `admin/` | The `pyexchange-admin` command line |
| `adminops/`, `setup/`, `rehearsal/`, `ops/` | The admin panel's back end, the first-run wizard, the first-run rehearsal, the deploy and backup tooling |
| `web/` | The web UI (mail, calendar, contacts, reminders, notes, admin panel) and its JavaScript |
| `security/` | One file per security finding, named after it; grouped by `auth/`, `content/`, `dos/`, `mail/`, `ops/`, `parse/`, `web/`, `xews/` |
| `harness/` | Tests of the test harness itself: the schema hook, the blob-store audit, the lock probe, memory freeing |
| `repo/` | Guards on the repository itself (see below) |

Shared helpers are in `tests/support/` (an in-process server, MIME and iMIP builders, a fake rspamd, the schema
validation hook). `pyproject.toml` puts `tests/support` and `tests/device` on `sys.path`, so a test imports a
helper by its bare name (`from inprocess_server import ...`). `tests/fixtures/` holds data files and
`tests/schemas/` the vendored XSDs. A test module that uses another test module's helpers imports it by its
package, for example `from sending.test_one_reading import ...`. File names keep a short id from when
they were written; the module's docstring says why the test exists.

### Schema validation

`tests/conftest.py` installs a hook on every EAS and EWS application a test builds
(`tests/support/schema_validation.py`). Every response any test produces is validated against Microsoft's XSDs
(compiled from `tests/schemas/`): an EWS response as a SOAP envelope, an EAS response by decoding the WBXML
with the server's own codec and checking the resulting XML. It also checks what the schemas cannot say, such as
that binary-valued elements are WBXML `OPAQUE` and not text. A violation fails the test at teardown, unless
`tests/schemas/known_violations.py` lists it (each entry names what owns the fix) or the test carries
`@pytest.mark.no_schema_validation` because it provokes a bad response on purpose. This catches, without any
device, the kind of bug where an Apple client rejects or misreads what the server sends.

## Layer 3: devices

| Directory | What it is |
|---|---|
| `tests/device/real/` | **Real recordings**: sanitised traffic of a real Mac (macOS 27) and iPhone (iOS 26) in `corpus_real/`, replayed against a fresh server, with the leak checks that keep personal data out of them |
| `tests/device/replay/` | The replay harness (`runner.py`, `transcript.py`, `substitution.py`), the **synthetic** transcripts in `corpus/` and their generator |
| `tests/device/scenarios/` | **Device-shaped scenarios**: our own iPhone-like (EAS 16.1) and Mac-like (EWS) clients act on one mailbox |

Only `tests/device/real/` is evidence of what a real device sends. The scenarios and the synthetic corpus are
this project's model of it.

**Recordings.** The server has a capture mode (`PYEXCHANGE_CAPTURE_MAILBOXES`) that writes every request and
response of designated test mailboxes. A real recording is made once per OS release and replayed on every
run. `replay/make_real_corpus.py` cuts sanitised transcripts out of raw captures:

```bash
PYTHONPATH=tests/support:tests/device uv run python -m replay.make_real_corpus CAPTURES [--out D] [--mailbox ADDRESS] [--hashes PATH] [--verify|--check]
```

The raw captures stay outside the repository (extract them into a scratch directory and delete them
afterwards). The sanitiser (`replay/sanitise.py`) replaces addresses, names, subjects, bodies and places with
placeholders and normalises ids and keys. Before anything is written, a leak gate checks that no identifying
token of the capture survives. `--hashes` writes the salted hashes of those tokens to a file kept outside the
repository; `tests/device/real/test_real_corpus_leak.py` uses that file when `PYX_FORBIDDEN_HASHES` names it, and
otherwise runs an always-on allowlist check. Never loosen a check to make a transcript pass: a failure means a
file under `corpus_real/` carries personal data, so regenerate it with the sanitiser fixed. The committed
recordings are five sequences: account set-up, Mail start-up, a calendar edit, a push session and a GAL search.

**Synthetic corpus.** `tests/device/replay/corpus/*.jsonl` is generated by driving a fresh in-process server
with Apple-shaped requests while capture mode is on:

```bash
PYTHONPATH=tests/support:tests/device:tests uv run python -m replay.make_seed_corpus [--out DIR]
```

The output is byte-stable for a given server; if a regeneration changes the files without a server change,
something started leaking nondeterminism (`replay/test_corpus_drift.py` checks this).

**Scenarios.** A scenario acts on one device and asserts on the other, against one in-process server. The
pattern to copy is in `tests/device/scenarios/devices.py` and any `test_*.py` beside it.

## Running the tests

```bash
uv run pytest tests/eas tests/ews          # some areas
uv run pytest tests/device/real            # the real-device layer alone
uv run pytest --ignore=tests/device        # layer 1 alone
```

A change is checked with its own tests and the neighbouring files, plus `uv run ruff format --check .`,
`uv run ruff check` and `uv run ty check`. The whole suite is for a release or a deploy, not for every commit.
It takes hours on a small host and wants the machine to itself. Run it from a separate checkout, never from the
one a service is running from:

```bash
scripts/test_in_image.sh         # the same, on the Python the server ships on (needs Docker)
scripts/full_suite.sh            # also runs the first-run rehearsal and records coverage and per-test times
```

The release gate is `scripts/test_in_image.sh`: it runs `scripts/full_suite.sh` (or any command given to it)
inside the base image of the Dockerfile's runtime stage, with the Dockerfile's uv and git added, the checkout
mounted and the virtualenv in a Docker volume over its `.venv` (where the ops tests run the deployed commands
from, as on a systemd install; a host's own `.venv` is left alone), memory capped (`PYX_TEST_MEMORY`, default
`4g`). The tests then see
the CPython and the Debian SQLite that production runs, which a host's or a CI runner's own Python may differ
from (a SQLite built without URI support, a different allocator). CI (`.github/workflows/ci.yml`) runs in the
same image, and `tests/ops/test_ci_image.py` keeps the two equal. `scripts/full_suite.sh` on its own tests
the host's Python.

`scripts/full_suite.sh [OUT_DIR] [pytest args]` writes `pytest.log`, `junit.xml`, `coverage.json`,
`coverage.txt` and the commit to `OUT_DIR` (default `.full-suite/<time>-<sha>/`). It caps its memory with
`systemd-run` where that is available, so a runaway test cannot take the session down.

### Opt-in switches

Some tests are skipped unless an environment variable asks for them:

| Variable | What it enables |
|---|---|
| `PYX_REHEARSAL=1` | The first-run rehearsal in `tests/rehearsal/`: real subprocesses, about a minute (`full_suite.sh` sets it) |
| `PYX_OPS_INTEGRATION=1` | Tests of the backup tooling against a real object-storage bucket (needs `boto3`, the `litestream` binary and bucket settings, see `tests/ops/`) |
| `PYX_*_TABLE` | Measurement tables of the send path (peak memory, parse cost, gates): they record figures and assert none |
| `PYX_GOLDEN_DIR` | Switches the golden-file tests from asserting to recording into that directory |
| `PYX_FORBIDDEN_HASHES` | The hash list for the real-recording leak check |
| `PYX_SEC1_OPEN=1` | Runs the security findings that are open by decision as plain tests, to read their failures |

The open security findings are strict expected failures (`tests/security/conftest.py`): when one is fixed the
test passes, the suite reports an unexpected pass, and its entry comes off the list. Never delete or loosen a
failing test to get a green run.

## Coverage

Line coverage of `src/pyexchangeserver` is measured with `scripts/full_suite.sh`, using
`COVERAGE_CORE=sysmon` (Python's `sys.monitoring`), which costs about 1 % of run time. Branch coverage is
off: on Python 3.12 it would cost about 40 %. The figures of the release are in the table below. One path is left out of the measurement
(`pyexchangeserver/zz_probe/*` in the source tree, a file name that does not exist, which one harness test uses to fake a call
site). The code holds 43 `# pragma: no cover` lines, each a guard for a state the schema rules out. Code that
runs only in a subprocess (the rehearsal's server, the CLI tests' `pyexchange-admin`) is not counted, so the
figure is if anything low. The Interop suites run on a Windows runner and are not part of the figures.

```bash
scripts/test_in_image.sh                               # the whole suite on the shipped Python; writes coverage.{json,txt}
COVERAGE_CORE=sysmon uv run pytest --cov tests/device  # one layer
```

### The release's figures

Line coverage of the server's code (`src/pyexchangeserver`, 403 files, 64 358 statements), measured by the whole
suite on the code of release 0.1.0 (2026-11-12; `scripts/full_suite.sh` locally, and CI's eight shards together).

| What ran | Tests | Lines covered | Coverage |
|---|---:|---:|---:|
| The whole suite (layers 1 and 3, with the first-run rehearsal) | 27 212 | 61 759 | **96.0 %** |
| The device layer alone (`tests/device`: real recordings, synthetic transcripts, device-shaped scenarios) | 719 | 34 700 | 53.9 % |
| The real Apple-device recordings alone (`tests/device/real`) | 46 | 16 159 | 25.1 % |

The last row is what the traffic of a real Mac and iPhone reaches today. (Seven of its 46 tests check the
recordings against the private list of what the raw captures held, and run only where that list is given:
see "Layer 3" above.)

By package:

| Package | Statements | Coverage |
|---|---:|---:|
| `web` | 14 913 | 96.5 % |
| `ews` | 11 496 | 95.8 % |
| top-level modules (delivery, meetings, outgoing, ...) | 8 224 | 95.6 % |
| `content` | 7 401 | 96.2 % |
| `eas` | 6 890 | 97.3 % |
| `smtp` | 3 935 | 96.2 % |
| `adminops` | 3 900 | 93.6 % |
| `store` | 2 914 | 98.0 % |
| `admin` | 2 920 | 94.7 % |
| `setup` | 1 343 | 89.0 % |
| `rules` | 304 | 97.7 % |
| `autodiscover` | 118 | 100.0 % |

Least covered files of 20 statements or more:

| File | Coverage | Lines not run |
|---|---:|---:|
| `capture.py` (the logging stub for the first device experiment) | 57.9 % | 40 |
| `web/apps/contacts/vcard.py` | 62.0 % | 27 |
| `setup/preflight.py` (the wizard's DNS and port checks: real network) | 67.3 % | 51 |
| `setup/testhooks.py` | 70.7 % | 17 |
| `adminops/selfrestart.py` (the start-up self-restart check) | 72.6 % | 43 |
| `content/exportmime.py` | 73.9 % | 24 |
| `ews/permission_set.py` | 81.4 % | 16 |
| `mailaddr.py` | 83.9 % | 10 |
| `ews/itemkeys.py` | 84.0 % | 40 |
| `web/apps/admin/domains_model.py` | 84.1 % | 36 |

## Guards on the repository

`tests/repo/` holds tests that read the tree rather than run the server:

* `test_no_personal_data.py` runs the generic checks of `scripts/pii_scan.py` over every tracked file: host
  names and e-mail domains outside the reserved example names, public IP addresses outside the documentation
  ranges, home-directory paths, private keys and well-known token formats. Examples in code and documents use
  `example.org`, `example.net`, `example.com`, `*.example`, `*.test` and the documentation address ranges.
* `test_internal_references.py` fails when a file cites a planning document or a work item that is not in the
  repository, and when a path named in text (`docs/...`, `tests/...`) does not exist. Comments state their
  reasons in place.
* `test_third_party.py` checks that `THIRD_PARTY.md` lists every package a server install runs on, each with a
  licence that fits MIT.

## The Interop suites as the acceptance gate

Layers 1 and 3 test the server against this project's reading of the protocols and against what Apple's
clients are known to send. Microsoft's suites test it against Microsoft's reading. A protocol change is merged
only when the Interop workflows that cover it are green. Which suites run, and how many cases each selects, is
in [protocol-coverage.md](protocol-coverage.md). Do not edit anything under `interop/`, or a workflow's
`*_TESTS` or `TEST_CASE` list, to make a failing case pass; a failing case is a finding about the server.
