# Measuring the cost of sending mail

Use this harness to answer questions such as “Does attaching a photo on my phone hold
up another person's Inbox?” It measures peak memory, response time, delivery time and
how long a second writer waits for SQLite. Each scenario starts a fresh local server
and delivers to a local SMTP sink.

You need Linux, `/proc`, a working `systemd-run --user` with memory limits, and the
project's development dependencies. For ordinary regression tests, start with
[tests/sending](../../tests/sending/) and [the pytest lock probe](../../tests/support/write_lock_probe.py).
Pytest doesn't collect this harness.

## Try one message

Start in the repository root at a fixed revision. Use a fresh private output directory
outside the checkout. **Repeating a scenario and size replaces its working directory**,
including any previous logs there.

```bash
uv sync --locked
cd scripts/send1_measure
measure_python="$PWD/../../.venv/bin/python"
measure_dir=$(mktemp -d /tmp/pyx-measure-XXXXXXXX)

measure_send() {
    systemd-run --user --scope --quiet -p MemoryMax=400M -p MemorySwapMax=0 -- \
        "$measure_python" "$@"
}

measure_send run.py "$measure_dir" eas_sendmail:1
measure_send analyze.py "$measure_dir"
measure_send tables.py "$measure_dir/summary.jsonl"
```

Look for a `send` row without `ERROR`. A small run has taken about 15 seconds.
`run.py` appends one record per run to `runs.jsonl`. `analyze.py` writes `summary.jsonl`
and prints a table. `tables.py` prints Markdown for a report.

**Run one matrix at a time.** The harness uses fixed ports on `127.0.0.1`. Keep 28443
(Exchange), 28444 (webmail), 28025 (inbound SMTP), 28587 (submission), 28465 (SMTPS)
and 28026 (sink) free.

## Choose a scenario and size

Give `run.py` one `scenario:MiB[,MiB...]` argument per scenario. Size means the total
size of the photos, each up to 5 MiB. Encoding makes the message larger. A 64 KiB
photo warms up the server before measurement.

```bash
matrix_dir=$(mktemp -d /tmp/pyx-measure-XXXXXXXX)
measure_send run.py "$matrix_dir" eas_sendmail:1,10,25,45 ews_createitem_mac:10
measure_send analyze.py "$matrix_dir"
```

| What you're investigating | Scenarios in [client.py](client.py) |
|---|---|
| An iPhone sending a message, reply or forward | `eas_sendmail`, `eas_smartreply`, `eas_smartforward` |
| A Mac creating a message or sending a saved draft | `ews_createitem_mac` (two CreateItem requests), `ews_senditem` |
| A browser upload and send | `web_send` |
| A mail client or scanner | `smtp_msa` for submission, `smtp_auth25` for an older device. The test server explicitly enables `PYEXCHANGE_SMTP_MX_AUTH=1`. |
| Incoming mail with or without a rule | `rule_forward`, `rule_redirect`, `inbound` |
| Another device working during a large send | `eas_concurrent` adds a small send and FolderSync, `eas_two_large` adds a second large send. |
| Copying a stored message into Sent Items | `ews_copyitem` |
| Flagging, then marking a stored message read | `ews_flag` measures the `send` and `readmark` windows. |
| Deleting a shared message | `delete_message` measures the first mailbox's HardDelete in `send` and the final copy in `last-copy`. |

## Read the results

Each row describes one measurement window. Start with `reply` for what the sender felt
and `wait` for the effect on someone else. A long `relay` with a short `reply` means
the server answered before the copy reached the sink.

| Column | Meaning |
|---|---|
| `att`, `mime` | Photo size and largest parsed message, in MiB |
| `peak`, `xMIME` | Peak resident memory above the starting level, in MiB and as a multiple of message size. The probe resets `VmHWM` before each window. See `cgroup_peak` in `runs.jsonl` for the whole server scope. |
| `peak in` | Processing step when memory peaked |
| `reply`, `relay` | Seconds to answer the client and to reach the sink |
| `hold` | Longest write lock in seconds, from `BEGIN IMMEDIATE` until commit returns |
| `wait`, `>5s` | Longest wait for a second writer and count beyond the five-second busy timeout. The probe tries every 20 ms. |
| `parse`, `ser` | Whole-message parses and serialisations. The events also record attachment decodes and call sites. |
| `blobs`, `into` | Total MiB written as blobs and the breakdown by table, for example `item 123.2, attachment 90.0, outbound_message 61.6` |
| `wal` | MiB of growth in the write-ahead log (WAL) |
| `cpu` | Server CPU seconds |
| `slots` | Maximum simultaneous large sends, total slots taken and number that waited |

**Blob bytes and WAL growth measure different things.** The probe counts bound values
of at least 64 KiB on INSERT or UPDATE, incremental writes via `blobio.write_blob` and
copies via `blobio.copy_blob`. See `blob_write_by_table_mib` for each table, including
the shared `blob_data` table. SQLite's `secure_delete` can add zeroed pages to the WAL.
A checkpoint can also leave space to reuse, so `wal` can be zero even when a transaction
wrote pages. Deleting the last copy is one example.

### Did two sends overlap?

`eas_two_large` starts the second phone one second after the first, with the relay
running. Compare `slots` with `server.log` and the `slot` events in `server-events.jsonl`.

| Example | How to interpret it |
|---|---|
| `2/2/0` | Both held slots together. The second `take` preceded the first `give`. Check `slot_sizes_mib` to confirm the message sizes. |
| `1/2/0` and `waits for the front-door turn` | The HTTP request waited before the server read the second body. |
| `1/2/1` and `waits for a large-send slot` | Both bodies arrived. The second send waited for a slot. |

For a small demonstration, lower the request and send thresholds to 2 MiB. Eight MiB
of photos made an approximately 11 MiB message and allowed the sends to overlap on the
test host. Timing depends on the machine.

```bash
overlap_dir=$(mktemp -d /tmp/pyx-measure-XXXXXXXX)
thresholds=pyexchangeserver.httpguard.HUGE_REQUEST_BYTES=2097152,pyexchangeserver.smtp.submission.HUGE_SEND_BYTES=2097152
SEND1_SERVER_CAP=800M SEND1_PROBE_SET="$thresholds" \
    measure_send run.py "$overlap_dir" eas_two_large:8
measure_send analyze.py "$overlap_dir"
```

Try a second fresh directory and add `,pyexchangeserver.httpguard.HUGE_REQUESTS_AT_ONCE=1`
to `thresholds` to serialise these requests. The original comparison produced `2/2/0`
and `1/2/0` respectively. The summary also records `slots_max`, `slot_waits`,
`slot_wait_max_s` and `slot_without`.

## Compare two revisions

Keep the harness, scenario sizes and machine the same. Set `SEND1_WORKTREE` to the
absolute path of another fixed checkout with its own synced `.venv`. Use a new output
directory for each revision. Check the notes below the table before comparing numbers.

| Variable | Effect on the test server |
|---|---|
| `SEND1_SERVER_CAP`, `SEND1_SERVER_SWAP`, `SEND1_SERVER_HIGH` | Defaults are `2500M` maximum, zero swap and no `MemoryHigh`. The original service comparison used `2G`, `512M` and `1536M` respectively. |
| `SEND1_SERVER_MALLOC` | Set glibc's `MALLOC_MMAP_THRESHOLD_` in bytes. Leave empty for its default. One comparison used 131072. |
| `SEND1_PROBE_BLOBIO=0` | Bind blobs directly to INSERT to compare with incremental I/O. |
| `SEND1_PROBE_TRIM=0` | Disable `malloc_trim` to measure the effect of returning memory to the OS. |
| `SEND1_PROBE_SET` | Override module constants before startup with comma- or space-separated `module.NAME=value` entries. The probe reports missing names. |

By default the trim runs on a `malloc-trim` thread one second after the last large
slot returns (`TRIM_DELAY`). Check `trims`, `trim_s` and `trim_released_mib` for
count, time and resident memory returned. A negative `trim_margin_s` means the trim
started after the window ended. `after_mib` is resident memory at the end relative
to the start.

[server_probe.py](server_probe.py) times shared calls in `_STEPS` and checks for
`_OPTIONAL_STEPS` and `_OPTIONAL_METHODS` before hooking newer code. These include
draft loading, web uploads, rule sends after commit, SMTP DATA, header edits and ARC
sealing. Missing steps appear under `steps not in this code`. Keep seed data and
requests compatible with the older checkout when adding probes.

## Files, limits and cleanup

[run.py](run.py) starts [seed.py](seed.py), the [server probe](server_probe.py),
[client.py](client.py) and [sink.py](sink.py) in separate memory-limited scopes.
The seeder gets 2500M, the sink 800M and the client 1500M, each without swap. The
[second writer](lockprobe.py) shares the 400M harness scope. The server has the limits
above. Check that your machine has room for the concurrent processes.

The server starts with a clean environment, a temporary home and database, generated
TLS and DKIM keys, SRS, inbound authentication and webmail. Rspamd is off. The
[message builder](common.py) uses test addresses. All outgoing mail goes to the
local sink, which records sizes and discards the messages.

Each `<scenario>-<MiB>` directory contains `client-result.json`, `server-events.jsonl`,
`lockprobe.jsonl`, `sink.jsonl`, `server.log` and **private test keys**. Keep these
directories private. Share reviewed [analysis](analyze.py) or [tables](tables.py)
instead. The harness removes the database, WAL and shared-memory files when a run ends.
For long background runs, `cleaner.sh OUT_DIR LOG` removes older finished databases
until the log contains `exit=`. Use it only with this harness's scratch directory.
