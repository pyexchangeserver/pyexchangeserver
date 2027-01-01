# Testing a change

You can run a useful first check without setting up a mail domain, connecting a phone or
starting a separate server. From the root of your checkout, run these tests for ActiveSync
message bodies and Exchange Web Services folders.

```bash
uv sync --locked
uv run pytest -q tests/eas/test_bodypart.py tests/ews/test_ews_folders.py
```

The tests start their own instances where needed. If a case fails, run the file again with
`-x -vv` to stop at the first failure and see the full test name. Use `-k 'part_of_name'`
to narrow the run. See the [test directory guide](../tests/README.md) to pick the next file.

| What you want to check | Where to start |
|---|---|
| A bug that only shows up on an iPhone or Mac | [Replaying device traffic](#replaying-device-traffic) |
| A reply an app ignores or rejects | [Checking the response format](#checking-the-response-format) |
| A fix before you open a pull request | [Local checks and CI](#local-checks-and-ci) |
| An upgrade before you deploy it | [Running the full suite](#running-the-full-suite) |
| How much code a run exercised | [Reading coverage](#reading-coverage) |

## Replaying device traffic

For a report like “I changed a meeting on my Mac but my phone still shows the old time”,
start with the Mac calendar recording. To follow the change across both devices, use a
scenario. Only the recordings show what a particular Apple client actually sent.

| Run from the repository root | What it tests |
|---|---|
| `uv run pytest tests/device/real` | Five sanitised recordings from macOS 27 and iOS 26, replayed against a fresh server. The Mac sequences cover account setup, Mail startup and a calendar edit. The phone sequences cover push and a global address list search. |
| `uv run pytest tests/device/scenarios` | Simulated EAS 16.1 and EWS clients sharing a mailbox. Change an item on one side and check it on the other. [Device helpers](../tests/device/scenarios/devices.py) |
| `uv run pytest tests/device/replay` | The replay code and four generated transcripts. These use requests constructed by the project. [Replay helpers](../tests/device/replay/) |
| `uv run pytest tests/device` | All three groups together. |

### Updating generated transcripts

If you changed an expected response, inspect the difference first. Regenerate the synthetic
files with the command below and review the diff before committing. With the same server code,
two runs should produce identical bytes. [The drift test](../tests/device/replay/test_corpus_drift.py)
helps catch unintended differences, such as a timestamp that wasn't normalised.

```bash
PYTHONPATH=tests/support:tests/device:tests uv run python -m replay.make_seed_corpus
git diff -- tests/device/replay/corpus
```

### Working with private captures

**Use a dedicated test account with invented data.** Capture mode can record private messages,
addresses and device details, even when it masks credentials. Keep raw files and hash lists out
of the checkout, issue tracker and CI logs. You can run the committed replays without any of them.

1. Set `PYEXCHANGE_CAPTURE_MAILBOXES` to the test address and `PYEXCHANGE_CAPTURE_DIR` to a
   private directory outside the repository. Restart the test instance, reproduce the interaction,
   then disable capture and restart. For a new recording, add its date, time window and client
   to `SEQUENCES` in [the extractor](../tests/device/replay/make_real_corpus.py).
2. Set `capture_dir` below to that directory. The first run writes sanitised files to a separate
   private directory and replays them. Add `--mailbox ADDRESS` if you captured several accounts.

   ```bash
   capture_dir=/path/to/private/captures
   review_dir=$(mktemp -d)
   PYTHONPATH=tests/support:tests/device uv run python -m replay.make_real_corpus \
       "$capture_dir" --out "$review_dir/transcripts" --hashes "$review_dir/hashes" --verify
   ```

3. Inspect the files before copying any into [the recording directory](../tests/device/real/corpus_real/).
   The [sanitiser](../tests/device/replay/sanitise.py) replaces addresses, names, subjects,
   bodies and locations, normalises IDs and keys, then checks for identifying tokens. A scan
   can't guarantee anonymity. If anything survives, fix the sanitiser and regenerate.
4. After copying the reviewed transcripts, check them against the salted hashes from the same
   capture. The regular allowlist checks run even without the private file.

   ```bash
   PYX_FORBIDDEN_HASHES="$review_dir/hashes" uv run pytest tests/device/real
   ```

Use `--check` in place of `--verify` to compare a fresh extraction with the directory passed
to `--out` without rewriting it. Without `--out` the destination is the tracked corpus.
Delete the raw files and temporary copies once you're done.

## Checking the response format

A test can pass its own assertions and still fail at teardown. The
[schema validator](../tests/support/schema_validation.py) checks the response an Apple client
would have to parse. Start at the element path in the failure. A field can have the right value
but appear in the wrong order or namespace.

The validator checks EWS SOAP and decodes ActiveSync WBXML to XML. It also checks wire details
such as binary fields sent as WBXML `OPAQUE`. Empty ActiveSync successes and responses it can't
check are counted separately. See the [schema guide](../tests/schemas/README.md) for a diagnostic
command, exceptions and the source of the XSDs.

## Local checks and CI

Run the files for your change and nearby tests before you submit it. These commands check the
repository and Python code too.

```bash
uv run pytest tests/repo
uv run ruff format --check .
uv run ruff check
uv run ty check
```

The [repository tests](../tests/repo/) check for stale paths and planning references, missing
third-party licences, out-of-date settings documentation and signs of personal data. Use reserved
example domains such as `example.org` and IP addresses from the documentation ranges.
[The scanner](../scripts/pii_scan.py) also looks for private keys, token formats and home paths.

- **Linux CI** runs on pull requests and pushes to `main`. It checks lint and types and runs
  pytest in eight groups balanced by [recorded durations](../tests/durations.json). The coverage
  report combines the groups.
- **Windows smoke tests** boot the server and run selected tests on changes that can affect Windows.
- **Microsoft Interop** checks a protocol change against Microsoft's own tests on Windows. Wait
  for the relevant [suite results](protocol-coverage.md#microsoft-interop-test-suites) before
  merging. Keep `interop/` and the workflows' case lists intact when investigating a failure.

The tests of the web pages run the shipped scripts with Node.js or Deno. They are skipped where
neither is installed, so install one of them before you change a script in `web/static/js/`.

To run the local code tests without the device tests, use `uv run pytest --ignore=tests/device`.
This still runs most of the suite and can take hours.

## Running the full suite

**Use a separate checkout from the one running your mail service.** Allow several hours on a
small VM. Run one large job at a time. Choose one of these scripts.

| Command | When to use it |
|---|---|
| `scripts/test_in_image.sh` | Release check. Runs the full suite in Docker with the CPython and Debian SQLite versions used by the server image. |
| `scripts/full_suite.sh` | Check the Python and SQLite versions on your host. Uses a memory-limited `systemd-run` scope where available. |

The Docker script mounts the checkout, puts the virtual environment in a separate volume and
leaves the host's `.venv` alone. `PYX_TEST_MEMORY` sets the container memory cap (default `4g`).
It also accepts a command to run in place of the full suite. [CI uses the same base image](../tests/ops/test_ci_image.py).

Both full runs include the first-run rehearsal. Look under `.full-suite/<time>-<sha>/` for the
commit, working tree status, `pytest.log`, per-test times in `junit.xml` and line coverage in
`coverage.json` and `coverage.txt`. To choose the output location or pass extra pytest options,
use `scripts/full_suite.sh OUT_DIR [pytest options]`.

### Optional checks and recording modes

| Variable | Effect |
|---|---|
| `PYX_REHEARSAL=1` | Starts real subprocesses for the [setup rehearsal](../tests/rehearsal/). Allow about a minute. The full suite enables it. |
| `PYX_OPS_INTEGRATION=1` | Exercises backups against a real object storage bucket. Requires `boto3`, `litestream` and [bucket settings](../tests/ops/). |
| `PYX_*_TABLE` | Prints send-path measurements such as peak memory and parse costs. These tables have no pass thresholds. |
| `PYX_GOLDEN_DIR` | Records new expected files in the chosen directory instead of comparing current results. Review them before replacing any fixtures. |
| `PYX_FORBIDDEN_HASHES` | Adds private capture checks to the device tests. |
| `PYX_SEC1_OPEN=1` | Runs any security cases listed as open as ordinary tests. |

The [security test configuration](../tests/security/conftest.py) marks any listed open findings
as strict expected failures. Once a fix makes one pass, remove the corresponding entry. Preserve
the regression test.

## Reading coverage

`scripts/full_suite.sh` measures line coverage of `src/pyexchangeserver` with Python's
`sys.monitoring`. To see what just the device tests reach, run this command.

```bash
COVERAGE_CORE=sysmon uv run pytest --cov tests/device
```

The figures exclude work done only in subprocesses (such as a separate `pyexchange-admin`) and
the Windows Interop jobs. A harness test uses a fictitious `zz_probe` path that's excluded too.
Line coverage added about 1% to the measured runtime. Branch coverage would have added about
40% on Python 3.12, so it's off.

### Release 0.1.0

These historical figures are from 12 November 2026, with 64,358 statements across 403 files.
The release had 43 `# pragma: no cover` lines for guards against states the schema rules out.
Use the latest run's report for the current checkout.

| What ran | Tests | Lines covered | Coverage |
|---|---:|---:|---:|
| Whole pytest suite, including the first-run rehearsal | 27 212 | 61 759 | **96.0 %** |
| All device tests (`tests/device`) | 719 | 34 700 | 53.9 % |
| Apple recordings only (`tests/device/real`) | 46 | 16 159 | 25.1 % |

Seven of the 46 recording tests needed the private hash list described above.

#### Coverage by package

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

#### Lowest coverage among files with at least 20 statements

| File | Coverage | Lines not run |
|---|---:|---:|
| `capture.py` (the logging stub for the first device experiment) | 57.9 % | 40 |
| `web/apps/contacts/vcard.py` | 62.0 % | 27 |
| `setup/preflight.py` (the wizard's live DNS and port checks) | 67.3 % | 51 |
| `setup/testhooks.py` | 70.7 % | 17 |
| `adminops/selfrestart.py` (the start-up self-restart check) | 72.6 % | 43 |
| `content/exportmime.py` | 73.9 % | 24 |
| `ews/permission_set.py` | 81.4 % | 16 |
| `mailaddr.py` | 83.9 % | 10 |
| `ews/itemkeys.py` | 84.0 % | 40 |
| `web/apps/admin/domains_model.py` | 84.1 % | 36 |
