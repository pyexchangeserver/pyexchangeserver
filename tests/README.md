# Finding a test

Start from the repository root. For example, if a Mac misses a folder change, run the
EWS folder tests first, then the Mac recordings.

```bash
uv sync --locked
uv run pytest -q tests/ews/test_ews_folders.py
uv run pytest -q tests/device/real -k macos
```

Use `uv run pytest --collect-only -q tests/ews` to see test names before running a whole
directory. The module docstring usually explains the bug or behaviour behind the test.

## Where to look

| You're changing | Test directories |
|---|---|
| iPhone and iPad sync, push, provisioning or WBXML | [eas](eas/) |
| Mac item and folder operations, subscriptions or meetings | [ews](ews/) |
| How a change travels from one device to another | [device/scenarios](device/scenarios/), [real recordings](device/real/), [generated replays](device/replay/) |
| SMTP submission, delivery, relay, spam filtering or sender checks | [smtp](smtp/) |
| MIME, headers, TNEF, text conversion or threading | [mail](mail/) |
| Meetings, free/busy, recurrence or repeating tasks | [calendaring](calendaring/), [time zones](timezones/) |
| Inbox rules or Out of Office | [rules](rules/) |
| SQLite schema, migrations, blobs or sync state | [store](store/) |
| Send memory, write locks or concurrency limits | [sending](sending/) |
| Autodiscover, HTTP limits, sign-in, capture, TLS reload or shutdown | [server](server/) |
| Web apps, JavaScript or admin pages | [web](web/) |
| Admin commands or the admin panel's back end | [admin](admin/), [adminops](adminops/) |
| Initial setup, deployment or backups | [setup](setup/), [first-run rehearsal](rehearsal/), [ops](ops/) |
| A security fix | [security](security/) and the affected area above |
| Test helpers or the schema validator | [harness](harness/) |
| Paths, settings documentation, third-party licences or privacy checks | [repo](repo/) |

## Adding a case

1. Find the closest existing test and copy its setup. Reproduce the reported behaviour with
   invented data, such as addresses at `example.org`.
2. Look in [support](support/) for an in-process server, MIME and meeting builders, fake rspamd
   and other shared helpers. Pytest adds `tests/support` and `tests/device` to the import path,
   so use `import inprocess_server`. For a helper from another test file, import its package,
   for example `from sending.test_one_reading import ...`. Reusable data goes in [fixtures](fixtures/).
3. Check the result the user would see. If the client expects XML, the [schema validator](schemas/README.md)
   also checks the response at teardown. Run the case and neighbouring files.

See the [testing guide](../docs/testing.md) for recording privacy, optional checks, Microsoft
Interop and the full release run.
